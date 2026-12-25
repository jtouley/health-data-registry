"""The trusted gate's ratchet: each rule fails a change that weakens a check and passes one that does not.

Every marker the ratchet looks for is spelled here in two pieces ("# no" + "qa"), so this file trips none of them
itself (test_the_gate_files_trip_none_of_their_own_markers).
"""

from __future__ import annotations

import io
import re
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

from health_data_registry import ratchet as r
from health_data_registry.ratchet import Change, Finding, Snapshot

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "trusted-gate.yml"

SKIP = "@pytest.mark." + "skip"
SKIPIF = "@pytest.mark." + "skipif"
XFAIL = "@pytest.mark." + "xfail"
NO_COVER = "# pragma: " + "no cover"
NO_MUTATE = "# pragma: " + "no " + "mutate"
TYPE_IGNORE = "# type: " + "ignore"
NOQA = "# no" + "qa"
MYPY_INLINE = "# my" + "py: ignore-errors"
NO_VERIFY = "--no-" + "verify"
DESELECT = "--de" + "select"
HOOKS_PATH = "core." + "hooksPath"
OR_TRUE = "|| " + "true"
CI = ".github/workflows/ci.yml"


def check(
    base: dict[str, str],
    head: dict[str, str],
    *,
    allow: str | None = None,
    main_allow: str | None = None,
    required: list[str] | None = None,
    changes: list[Change] | None = None,
) -> list[Finding]:
    # The allowlist is the pull request's own (an entry lands with the change that needs it). It is added to the
    # head after the changes are worked out, so a test about another rule is not also a change to the allowlist.
    with_allow = dict(head)
    if allow is not None:
        with_allow[r.ALLOWLIST] = allow
    return r.check(
        r.changes_between(base, head) if changes is None else changes,
        Snapshot.of(base),
        Snapshot.of(with_allow),
        Snapshot.of(dict(base) if main_allow is None else dict(base, **{r.ALLOWLIST: main_allow})),
        required,
    )


def one(findings: list[Finding]) -> Finding:
    assert len(findings) == 1, [f.render() for f in findings]
    return findings[0]


# Output ------------------------------------------------------------------------------------------------------


def test_clean_replaces_control_characters_and_caps_the_length() -> None:
    assert r.clean("a\nb\rc\x1bd\x7fe") == "a?b?c?d?e"
    assert r.clean("::error::x") == "::error::x"
    assert r.clean("x" * r.LINE_TEXT_LIMIT) == "x" * r.LINE_TEXT_LIMIT
    long = r.clean("y" * (r.LINE_TEXT_LIMIT + 1))
    assert len(long) == r.LINE_TEXT_LIMIT
    assert long.endswith("yy...")


def test_render_names_file_line_rule_and_the_allowlist_entry() -> None:
    f = Finding("escape hatch", "src/a.py", 7, "adds x", "y = 1", True)
    assert f.render() == (
        "FAIL [escape hatch] src/a.py:7: adds x\n"
        f"    If it is needed, add the entry below to {r.ALLOWLIST} in this pull request, with a comment saying why;"
        " the gate's summary lists it for the review round:\n"
        "    Allowlist entry: src/a.py :: y = 1"
    )
    assert Finding("sealed sets", "eval/sealed/x", 0, "m").render() == (
        "FAIL [sealed sets] eval/sealed/x: m\n    Next step: Revert the change under eval/sealed/."
    )
    assert (
        Finding("other", "x", 0, "m", next_step="Do y.").render() == "FAIL [other] x: m\n    Next step: Do y."
    )
    assert Finding("other", "x", 0, "m").render() == "FAIL [other] x: m\n    Next step: Restore it."


def test_annotations_escape_what_could_end_or_forge_a_command() -> None:
    f = Finding("hooks", "a:b,c%.py", 3, "50% done\nnext\r")
    assert f.annotation() == "::error file=a%3Ab%2Cc%25.py,line=3,title=Trusted gate::50%25 done%0Anext%0D"
    assert Finding("x", "p", 0, "m").annotation() == "::error file=p,title=Trusted gate::m"


# Allowlist ---------------------------------------------------------------------------------------------------


def test_parse_allowlist_reads_entries_and_skips_comments_blanks_and_junk() -> None:
    text = (
        "# why\n\n  tests/a.py ::   x = 1  \nno separator\n :: nothing\npath :: \nb.py :: y :: z\n#c :: d\n"
    )
    assert r.parse_allowlist(text) == {("tests/a.py", "x = 1"), ("b.py", "y :: z")}
    assert r.parse_allowlist(None) == frozenset()


# Rule 5: sealed sets -----------------------------------------------------------------------------------------


def test_touching_the_sealed_sets_fails() -> None:
    f = one(check({"eval/sealed/a.json": "1"}, {"eval/sealed/a.json": "2"}))
    assert (f.rule, f.path, f.line, f.allowlistable) == ("sealed sets", "eval/sealed/a.json", 0, False)
    assert "eval/sealed/" in f.message


def test_moving_a_file_out_of_the_sealed_sets_fails_on_its_old_path() -> None:
    findings = check({}, {}, changes=[Change("eval/sealed/q.json", "eval/q.json")])
    assert [f.path for f in findings] == ["eval/sealed/q.json"]


def test_other_eval_files_are_not_sealed() -> None:
    assert check({"eval/dev/a.json": "1"}, {"eval/dev/a.json": "2"}) == []


# Rule 7: the allowlist and the gate change alone -------------------------------------------------------------


def test_the_allowlist_may_change_alone() -> None:
    assert check({r.ALLOWLIST: ""}, {r.ALLOWLIST: "tests/a.py :: x"}) == []


@pytest.mark.parametrize(
    "other", ["docs/dev/README.md", "CHANGELOG.md", "tests/test_ratchet.py", "changelog.d/gate-change.md"]
)
def test_the_gate_may_change_with_docs_and_its_own_files(other: str) -> None:
    head = {"src/health_data_registry/ratchet.py": "x = 1\n", other: "y\n"}
    assert check({}, head) == []


@pytest.mark.parametrize(
    "other",
    [
        "changelog.d/sub/x.md",
        "changelog.d/x.py",
        "changelog.d/x.md.sh",
        "scripts/changelog.py",
        "xchangelog.d/x.md",
        "changelog.d/README.md",
        "changelog.d/.x.md",
        "changelog.d/Bad Name.md",
        "changelog.d/Notes.md",
        "changelog.d/a.b.md",
    ],
)
def test_the_gate_with_anything_else_under_or_near_changelog_d_fails(other: str) -> None:
    """Only a changelog fragment comes with a gate change: a .md file directly in changelog.d/ whose name is
    lowercase letters, digits and hyphens. Nothing nested, no other file type, not the folder's README or a hidden
    file, and not the script that assembles them."""
    f = one(check({}, {"src/health_data_registry/ratchet.py": "x = 1\n", other: "y\n"}))
    assert f.rule == "gate files"
    assert f"1 other file: {other}" in f.message
    assert "changelog fragments (changelog.d/<short-name>.md)" in f.message


def test_a_changelog_fragment_is_what_the_changelog_script_calls_one() -> None:
    """The gate allows exactly the fragments scripts/changelog.py releases: the two name patterns are the same."""
    script = (ROOT / "scripts" / "changelog.py").read_text()
    name = re.search(r'^NAME = re\.compile\(r"(.+)"\)$', script, re.MULTILINE)
    assert name, "scripts/changelog.py no longer defines NAME as a single raw-string pattern"
    assert r.CHANGELOG_FRAGMENT.pattern == r"changelog\.d/" + name.group(1)


def test_the_gate_with_other_code_fails() -> None:
    head = {".github/workflows/trusted-gate.yml": "on: {}\n", "src/health_data_registry/query.py": "x = 1\n"}
    f = one(check({}, head))
    assert (f.rule, f.path) == ("gate files", ".github/workflows/trusted-gate.yml")
    assert "1 other file: src/health_data_registry/query.py" in f.message
    assert "(.github/workflows/trusted-gate.yml)" in f.message


# Rules 2 and 6: escape hatches line by line ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "line", "what"),
    [
        ("tests/helpers.py", SKIP, "skip"),
        ("tests/helpers.py", SKIPIF + "(True, reason='x')", "skip"),
        ("tests/helpers.py", XFAIL, "skip"),
        ("tests/helpers.py", "from pytest import mark\n" + "@mark." + "xfail", "skip"),
        ("tests/helpers.py", "    pytest." + "skip('later')", "skip"),
        ("tests/helpers.py", "x = pytest." + "importorskip('y')", "skip"),
        ("tests/helpers.py", "@unittest." + "skipIf(True, 'x')", "skip"),
        ("tests/helpers.py", "        self." + "skipTest('x')", "skip"),
        ("pyproject.toml", f'addopts = "{DESELECT} tests/test_a.py::t"', "deselection"),
        ("Makefile", "\tpytest --ig" + "nore=tests/x", "deselection"),
        ("tests/conftest.py", "collect_ig" + "nore = ['x.py']", "deselection"),
        ("src/a.py", "def f():  " + NO_COVER, "no-cover"),
        ("src/a.py", "x = 1  " + NO_MUTATE, "no-mutate"),
        ("src/a.py", "x: int = y  " + TYPE_IGNORE + "[assignment]", "type-ignore"),
        ("src/a.py", "import os  " + NOQA + ": F401", "noqa"),
        ("src/a.py", "# ruff: no" + "qa", "noqa"),
        ("src/a.py", MYPY_INLINE, "inline mypy"),
        ("Makefile", "\truff check --extend-" + "ignore E1 src", "relaxation"),
        (CI, "        run: mypy --disable-" + "error-code attr", "relaxation"),
        ("Makefile", "\truff check --exit" + "-zero src", "relaxation"),
        (CI, "        run: make test " + OR_TRUE, "failure is ignored"),
        ("Makefile", "\tmake test " + OR_TRUE, "failure is ignored"),
    ],
)
def test_each_new_escape_hatch_fails(path: str, line: str, what: str) -> None:
    f = one(check({path: "a = 1\n"}, {path: f"a = 1\n{line}\n"}))
    assert f.rule == "escape hatch"
    assert what in f.message
    assert f.path == path
    assert f.line == 1 + line.count("\n") + 1
    assert f.text == line.splitlines()[-1].strip()
    assert f.allowlistable


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("docs/a.md", SKIP),  # prose about a mark is not a mark
        ("src/a.json", NOQA),
        ("Makefile", "\tcmd  " + TYPE_IGNORE),
        ("src/a.py", "skip = True"),
        ("src/a.py", "# type of x"),
        ("src/a.py", "# pragma: cover me"),
        ("src/a.py", "uv run mypy  # mypy is strict"),
        ("Makefile", "\ta || b"),
    ],
)
def test_lookalikes_and_other_file_types_do_not_trip(path: str, line: str) -> None:
    assert check({path: ""}, {path: line + "\n"}) == []


def test_an_escape_hatch_already_there_or_moved_does_not_trip() -> None:
    base = {"src/a.py": f"x = 1  {NOQA}\ny = 2\n"}
    head = {"src/a.py": f"y = 2\nz = 3\nx = 1  {NOQA}\n"}
    assert check(base, head) == []


def test_a_second_copy_of_an_existing_line_trips() -> None:
    line = f"x = 1  {NOQA}"
    f = one(check({"src/a.py": line + "\n"}, {"src/a.py": f"{line}\ny = 2\n{line}\n"}))
    assert f.line == 3


def test_a_renamed_file_is_compared_with_its_old_name() -> None:
    line = f"x = 1  {TYPE_IGNORE}"
    base = {"src/old.py": line + "\n"}
    head = {"src/new.py": line + "\n"}
    assert check(base, head, changes=[Change("src/old.py", "src/new.py")]) == []
    assert len(check(base, head, changes=[Change(None, "src/new.py")])) == 1


def test_an_allowlisted_line_passes_and_only_in_its_own_file() -> None:
    line = f"import os  {NOQA}: F401"
    allow = f"src/a.py :: {line}\n"
    assert check({"src/a.py": ""}, {"src/a.py": line + "\n"}, allow=allow) == []
    assert len(check({"src/b.py": ""}, {"src/b.py": line + "\n"}, allow=allow)) == 1


def test_deleted_binary_and_allowlist_files_are_not_scanned() -> None:
    assert check({"src/a.py": NOQA}, {}) == []
    assert check({}, {"assets/a.png": f"\0{NOQA}\n"}) == []
    assert check({r.ALLOWLIST: ""}, {r.ALLOWLIST: f"src/a.py :: x  {NOQA}\nMakefile :: {NO_VERIFY}\n"}) == []


@pytest.mark.parametrize(
    "line",
    [f"\tgit commit {NO_VERIFY}", "\tgit commit -am x -" + "n", f"\tgit config {HOOKS_PATH} /dev/null"],
)
def test_a_way_around_the_hooks_fails_and_cannot_be_allowlisted(line: str) -> None:
    f = one(check({"Makefile": ""}, {"Makefile": line + "\n"}, allow=f"Makefile :: {line.strip()}\n"))
    assert (f.rule, f.allowlistable, f.line) == ("hooks", False, 1)
    assert "git hooks" in f.message


def test_a_hook_bypass_in_prose_is_not_read_but_in_code_it_cannot_be_allowlisted() -> None:
    """The hooks rule reads every text file but prose (G12 of the gate audit): a doc may name a bypass to forbid it,
    but a config, script or settings file that could run one is read, and the finding can't be allowlisted."""
    line = f"Never use `{NO_VERIFY}`."
    assert check({"CONTRIBUTING.md": ""}, {"CONTRIBUTING.md": line + "\n"}) == []
    assert check({"docs/a.md": ""}, {"docs/a.md": line + "\n"}) == []
    command = f"git commit {NO_VERIFY} -m x"
    for path in (
        "Makefile",
        "scripts/go.sh",
        ".github/workflows/x.yml",
        "src/a.py",
        "pyproject.toml",
        "ci/extra.ini",
        ".envrc",
        "npm/package.json",
        ".claude/settings.json",
        "make/extra.mk",
        ".pre-commit-config.yaml",
    ):
        line = f'cmd = "{command}"' if path.endswith((".toml", ".ini")) else command
        f = one(check({path: ""}, {path: line + "\n"}, allow=f"{path} :: {line}"))
        assert (f.rule, f.allowlistable) == ("hooks", False), path


def test_the_gate_files_trip_none_of_their_own_markers() -> None:
    # Under mutmut the suite runs in mutants/, whose copy of the module is rewritten; read the checkout's own.
    source = ROOT.parent if ROOT.name == "mutants" else ROOT
    for rel in ("src/health_data_registry/ratchet.py", "tests/test_ratchet.py"):
        text = (source / rel).read_text(encoding="utf-8")
        assert check({rel: ""}, {rel: text}) == [], rel


# Rule 1: thresholds ------------------------------------------------------------------------------------------

MAKEFILE = "COV_FLOOR ?= 85\nMUTATION_FLOOR ?= 70\n"


def test_lowering_the_coverage_floor_fails() -> None:
    findings = check({"Makefile": MAKEFILE}, {"Makefile": MAKEFILE.replace("85", "80")})
    assert {(f.rule, f.path, f.line) for f in findings} == {("threshold", "Makefile", 1)}
    messages = sorted(f.message for f in findings)
    assert messages == [
        "lowers cov_floor from 85 to 80: COV_FLOOR ?= 80",
        "sets cov_floor to 80, below the project's floor of 85: COV_FLOOR ?= 80",
    ]
    assert not any(f.allowlistable for f in findings)


def test_raising_a_floor_passes() -> None:
    assert check({"Makefile": MAKEFILE}, {"Makefile": MAKEFILE.replace("85", "90").replace("70", "75")}) == []


def test_a_floor_below_the_projects_floor_fails_even_when_new() -> None:
    f = one(check({}, {".github/workflows/x.yml": "env:\n  MUTATION_FLOOR: '60'\n"}))
    assert f.line == 2
    assert f.message == "sets mutation_floor to 60, below the project's floor of 70: MUTATION_FLOOR: '60'"


@pytest.mark.parametrize(
    ("path", "before", "after", "name"),
    [
        ("scripts/precheck.sh", 'M="${MUTATION_FLOOR:-70}"', 'M="${MUTATION_FLOOR:-65}"', "mutation_floor"),
        ("scripts/m.py", 'ap.add_argument("--floor", type=float, default=70.0)', 'ap.add_argument("--floor", type=float, default=50)', "floor"),
        ("pyproject.toml", "[tool.coverage.report]\nfail_under = 85", "[tool.coverage.report]\nfail_under = 84.5", "fail_under"),
        ("Makefile", "\tpytest --cov-fail-under=85", "\tpytest --cov-fail-under 80", "cov_fail_under"),
        (CI, "  run: x --floor 70", "  run: x --floor=10", "floor"),
    ],
)  # fmt: skip
def test_each_spelling_of_a_floor_is_read(path: str, before: str, after: str, name: str) -> None:
    findings = check({path: before + "\n"}, {path: after + "\n"})
    assert any(f.message.startswith(f"lowers {name} from ") for f in findings), [f.render() for f in findings]
    assert all(f.rule == "threshold" and f.path == path for f in findings)


def test_lowering_another_threshold_fails_without_a_project_floor() -> None:
    f = one(check({"scripts/a.sh": "SIZE_THRESHOLD=10\n"}, {"scripts/a.sh": "SIZE_THRESHOLD=9.5\n"}))
    assert f.message == "lowers size_threshold from 10 to 9.5: SIZE_THRESHOLD=9.5"


def test_the_lowest_of_several_settings_is_compared() -> None:
    base = {"Makefile": "FOO_FLOOR = 50\nFOO_FLOOR = 60\n"}
    assert check(base, {"Makefile": "FOO_FLOOR = 55\nFOO_FLOOR = 50\n"}) == []
    f = one(check(base, {"Makefile": "FOO_FLOOR = 60\nFOO_FLOOR = 49\n"}))
    assert (f.line, f.message) == (2, "lowers foo_floor from 50 to 49: FOO_FLOOR = 49")


def test_removing_a_threshold_fails() -> None:
    f = one(check({"Makefile": "x\nFOO_FLOOR = 50\n"}, {"Makefile": "x\n"}))
    assert (f.line, f.message) == (0, "removes the threshold foo_floor (was 50 at line 2: FOO_FLOOR = 50)")


def test_a_threshold_turned_into_a_variable_or_negative_counts_as_removed() -> None:
    f = one(check({"Makefile": "FOO_FLOOR = 50\n"}, {"Makefile": "FOO_FLOOR = -1\n"}))
    assert f.message.startswith("removes the threshold foo_floor")


def test_deleting_a_file_with_a_threshold_fails_at_its_old_line() -> None:
    f = one(check({"scripts/a.sh": "#!/bin/sh\nBAR_THRESHOLD=3\n"}, {}))
    assert (f.path, f.line) == ("scripts/a.sh", 2)


def test_a_moved_threshold_file_is_compared_with_its_old_name() -> None:
    changes = [Change("scripts/a.sh", "scripts/b.sh")]
    assert check({"scripts/a.sh": "X_FLOOR=3\n"}, {"scripts/b.sh": "X_FLOOR=3\n"}, changes=changes) == []


def test_thresholds_outside_the_tool_configs_are_not_read() -> None:
    assert check({"src/a.py": "SCORE_FLOOR = 9\n"}, {"src/a.py": "SCORE_FLOOR = 1\n"}) == []
    assert check({"docs/x.md": "COV_FLOOR ?= 85\n"}, {"docs/x.md": "COV_FLOOR ?= 1\n"}) == []


@pytest.mark.parametrize(
    ("name", "floor"),
    [
        ("cov_floor", 85.0), ("fail_under", 85.0), ("cov_fail_under", 85.0), ("mutation_floor", 70.0),
        ("floor", 70.0), ("mutation_fail_under", 70.0), ("size_threshold", None), ("x_floor", None),
    ],
)  # fmt: skip
def test_minimum_for(name: str, floor: float | None) -> None:
    assert r.minimum_for(name) == floor


@pytest.mark.parametrize(
    ("path", "scoped"),
    [
        ("Makefile", True), ("pyproject.toml", True), (".pre-commit-config.yaml", True), ("setup.cfg", True),
        ("tox.ini", True), ("pytest.ini", True), (".coveragerc", True), ("mypy.ini", True), ("ruff.toml", True),
        (".ruff.toml", True), ("scripts/x.py", True), (CI, True), (".github/actions/setup/action.yml", True),
        ("src/Makefile", False), ("docs/pyproject.toml", False), ("tests/scripts/x.py", False),
    ],
)  # fmt: skip
def test_threshold_scope(path: str, scoped: bool) -> None:
    assert r.in_threshold_scope(path) is scoped


# Rule 2: TOML relaxations ------------------------------------------------------------------------------------

PYPROJECT = """\
[tool.ruff.lint]
select = ["E", "F", "S"]
ignore = ["E501"]

[tool.ruff.lint.per-file-ignores]
"tests/**" = ["S101"]

[tool.mypy]
files = ["src", "tools"]
strict = true
warn_unused_ignores = true

[tool.coverage.run]
source = ["pkg"]

[tool.mutmut]
source_paths = ["src/pkg/"]
"""


def toml_findings(
    new: str, path: str = "pyproject.toml", old: str = PYPROJECT, allow: str = ""
) -> list[Finding]:
    return [f for f in check({path: old}, {path: new}, allow=allow) if f.rule == "escape hatch"]


@pytest.mark.parametrize(
    ("old", "new", "message", "line"),
    [
        ('select = ["E", "F", "S"]', 'select = ["E", "F"]', "ruff select no longer has S", 2),
        ('ignore = ["E501"]', 'ignore = ["E501", "B008"]', "ruff ignore gains B008", 3),
        ('"tests/**" = ["S101"]', '"tests/**" = ["S101", "S608"]', "ruff per-file-ignores gains tests/**: S608", 6),
        ("strict = true", "strict = false", "mypy strict turned off", 10),
        ("strict = true\n", "", "mypy strict removed", 0),
        ("warn_unused_ignores = true", "warn_unused_ignores = false", "mypy warn_unused_ignores turned off", 11),
        ("strict = true", "strict = true\nignore_errors = true", "mypy ignore_errors turned on", 11),
        ("strict = true", 'strict = true\nfollow_imports = "skip"', "mypy follow_imports = skip", 11),
        ("strict = true", 'strict = true\ndisable_error_code = ["attr-defined"]', "mypy disable_error_code gains attr-defined", 11),
        ('files = ["src", "tools"]', 'files = ["src"]', "mypy files no longer has tools", 9),
        ("strict = true", 'strict = true\nexclude = ["^src/x"]', "mypy exclude gains ^src/x", 11),
        ('source = ["pkg"]', 'source = []', "coverage run.source no longer has pkg", 14),
        ('source = ["pkg"]', 'source = ["pkg"]\nomit = ["src/x.py"]', "coverage run.omit gains src/x.py", 15),
        ('source_paths = ["src/pkg/"]', 'source_paths = []', "mutmut source_paths no longer has src/pkg/", 17),
        ('source_paths = ["src/pkg/"]', 'source_paths = ["src/pkg/"]\ndo_not_mutate = ["src/pkg/x.py"]', "mutmut do_not_mutate gains src/pkg/x.py (a mutmut exclusion)", 18),
    ],
)  # fmt: skip
def test_each_toml_relaxation_fails(old: str, new: str, message: str, line: int) -> None:
    assert old in PYPROJECT
    f = one(toml_findings(PYPROJECT.replace(old, new)))
    assert f.message == f"relaxes a check: {message}"
    assert f.line == line
    assert f.allowlistable is (line > 0)


def test_mypy_overrides_coverage_report_and_mutmut_arguments() -> None:
    extra = """
[[tool.mypy.overrides]]
module = ["pkg.x"]
ignore_errors = true
disallow_untyped_defs = false

[tool.coverage.report]
exclude_lines = ["raise NotImplementedError"]
exclude_also = ["if TYPE_CHECKING:"]
omit = ["src/y.py"]
"""
    new = PYPROJECT + 'pytest_add_cli_args = ["-x"]\n' + extra
    messages = sorted(f.message.removeprefix("relaxes a check: ") for f in toml_findings(new))
    assert messages == [
        "coverage report.exclude_also gains if TYPE_CHECKING:",
        "coverage report.exclude_lines gains raise NotImplementedError",
        "coverage report.omit gains src/y.py",
        "mutmut pytest_add_cli_args gains -x (a mutmut exclusion)",
        "mypy override for pkg.x: disallow_untyped_defs turned off",
        "mypy override for pkg.x: ignore_errors turned on",
    ]


def test_an_unchanged_override_is_not_reported_again() -> None:
    override = '\n[[tool.mypy.overrides]]\nmodule = "pkg.x"\nignore_errors = true\n'
    assert toml_findings(PYPROJECT + override + "\n", old=PYPROJECT + override) == []
    f = one(toml_findings(PYPROJECT + override.replace("pkg.x", "pkg.y"), old=PYPROJECT + override))
    assert f.message == "relaxes a check: mypy override for pkg.y: ignore_errors turned on"


def test_tightening_the_toml_passes() -> None:
    new = PYPROJECT.replace('ignore = ["E501"]', "ignore = []").replace(
        'select = ["E", "F", "S"]', 'select = ["E", "F", "S", "B"]'
    )
    new += '\n[tool.mypy.overrides]\nmodule = "x"\nwarn_return_any = true\n'
    assert toml_findings(new.replace("[tool.mypy.overrides]", "[[tool.mypy.overrides]]")) == []


def test_a_per_file_ignore_is_located_on_its_own_line() -> None:
    old = PYPROJECT.replace('"tests/**" = ["S101"]', '"tests/**" = ["S101"]\n"scripts/**" = ["S603"]')
    new = old.replace('"scripts/**" = ["S603"]', '"scripts/**" = ["S603"]\n"src/x.py" = [\n  "S603",\n]')
    f = one(toml_findings(new, old=old))
    assert (f.line, f.text) == (8, '"src/x.py" = [')


def test_locate() -> None:
    text = "a b\nc d\nb c\n"
    assert r._locate(text, "c\0b") == (3, "b c")
    assert r._locate(text, "c\0zz") == (2, "c d")
    assert r._locate(text, "zz\0c") == (0, "")
    assert r._locate(None, "a") == (0, "")


def test_a_ruff_toml_is_read_at_its_top_level() -> None:
    f = one(
        toml_findings(
            'ignore = ["E501"]\n[lint]\nextend-ignore = ["S1"]\n', "ruff.toml", 'ignore = ["E501"]\n'
        )
    )
    assert (f.path, f.line, f.message) == ("ruff.toml", 3, "relaxes a check: ruff extend-ignore gains S1")


def test_a_toml_relaxation_may_be_allowlisted_by_its_line() -> None:
    new = PYPROJECT.replace('ignore = ["E501"]', 'ignore = ["E501", "B008"]')
    assert toml_findings(new, allow='pyproject.toml :: ignore = ["E501", "B008"]') == []


def test_an_unreadable_toml_fails() -> None:
    f = one(toml_findings("[tool.ruff\n"))
    assert (f.path, f.line, f.allowlistable) == ("pyproject.toml", 0, False)
    assert f.message.startswith("could not read it to check it (")


def test_an_unreadable_merge_base_toml_is_compared_as_empty() -> None:
    f = one(toml_findings('[tool.ruff.lint]\nignore = ["E1"]\n', old="[broken\n"))
    assert f.message == "relaxes a check: ruff ignore gains E1"


def test_a_huge_toml_is_not_parsed_and_fails() -> None:
    f = one(toml_findings("#" * (r.MAX_PARSE_BYTES + 1)))
    assert "too large to check" in f.message


def test_toml_items_helpers() -> None:
    assert r._items("a") == ["a"]
    assert r._items(["a", 1, {"b": 2}]) == ["a", "1", '{"b": 2}']
    assert r._items(3) == []
    assert r._pairs({"t/*": ["A", "B"], "u": "C"}) == {"t/*: A", "t/*: B", "u: C"}
    assert r._pairs(["x"]) == set()
    assert r._table({"a": {"b": {"c": 1}}}, "a", "b") == {"c": 1}
    assert r._table({"a": 1}, "a", "b") == {}


# A test module fixture ---------------------------------------------------------------------------------------

TESTS = """\
import pytest


def test_a():
    pass


@pytest.mark.parametrize("x", [1, 2, 3])
def test_b(x):
    pass


class TestC:
    def test_d(self):
        pass

    def helper(self):
        pass


def helper():
    pass
"""


def test_renaming_or_moving_a_test_passes() -> None:
    assert check({"tests/test_x.py": TESTS}, {"tests/test_x.py": TESTS.replace("test_a", "test_a2")}) == []
    moved = TESTS.replace("def test_a():\n    pass\n", "")
    head = {"tests/test_x.py": moved, "tests/unit/test_y.py": "def test_a():\n    pass\n"}
    assert check({"tests/test_x.py": TESTS}, head) == []


def test_a_renamed_module_is_compared_with_its_old_name() -> None:
    changes = [Change("tests/test_x.py", "tests/test_z.py")]
    assert check({"tests/test_x.py": TESTS}, {"tests/test_z.py": TESTS}, changes=changes) == []


def test_a_merge_base_that_does_not_parse_counts_as_empty() -> None:
    assert check({"tests/test_x.py": "def (:\n"}, {"tests/test_x.py": TESTS}) == []


# Rule 4: required checks -------------------------------------------------------------------------------------

CI_YML = """\
name: CI
on: [pull_request]
jobs:
  lint:
    name: Lint
    runs-on: ubuntu-latest
    steps:
      - run: make lint
  test:
    name: Test (Python ${{ matrix.python }})
    strategy:
      matrix:
        python: ["3.12", "3.13"]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - run: make test
  result:
    name: CI result
    if: always()
    needs: [lint, test]
    runs-on: ubuntu-latest
    steps:
      - run: echo done
"""
REQUIRED = ["CI result", "Test (Python 3.12)", "Analyze (python)"]


def required_findings(
    new: str, old: str = CI_YML, allow: str = "", required: list[str] | None = None
) -> list[Finding]:
    # Required-check entries count only from main's allowlist (MAIN_ONLY_RULES).
    found = check({CI: old}, {CI: new}, main_allow=allow, required=REQUIRED if required is None else required)
    return [f for f in found if f.rule == "required check"]


def test_an_unchanged_or_unrelated_change_passes() -> None:
    assert required_findings(CI_YML) == []
    assert required_findings(CI_YML.replace("make lint", "make lint lint2")) == []


def test_removing_or_renaming_a_required_check_fails() -> None:
    f = one(required_findings(CI_YML.replace("name: CI result", "name: CI summary")))
    assert (f.path, f.line, f.allowlistable) == (CI, 18, False)
    assert f.message.startswith(
        "removes or renames the required check 'CI result' (job 'result' at the merge base)"
    )
    f = one(required_findings(CI_YML.replace('"3.12", ', "")))
    assert "'Test (Python 3.12)'" in f.message
    assert f.line == 9


def test_a_second_job_reporting_a_required_check_fails() -> None:
    other = ".github/workflows/other.yml"
    impostor = (
        "jobs:\n  fake:\n    name: CI result\n    runs-on: ubuntu-latest\n    steps:\n      - run: true\n"
    )
    found = [f for f in check({CI: CI_YML}, {CI: CI_YML, other: impostor}, required=["CI result"])]
    f = one(found)
    assert (f.rule, f.path, f.line, f.allowlistable) == ("required check", other, 2, False)
    assert f.message.startswith("adds job 'fake', which reports the required check 'CI result'")


def test_moving_a_required_check_to_another_workflow_fails() -> None:
    other = ".github/workflows/other.yml"
    head = {
        CI: CI_YML.replace("name: CI result", "name: Other"),
        other: CI_YML.replace("name: Lint", "name: L2"),
    }
    found = [f for f in check({CI: CI_YML}, head, required=["CI result"]) if f.rule == "required check"]
    assert [f.path for f in found] == [other]


def test_a_new_required_check_may_be_added() -> None:
    assert required_findings(CI_YML, old="jobs: {}\n", required=["CI result"]) == []


def test_making_a_required_job_conditional_fails_and_may_be_allowlisted() -> None:
    new = CI_YML.replace("    if: always()\n", "    if: github.event_name == 'push'\n")
    f = one(required_findings(new))
    assert (f.line, f.allowlistable, f.text) == (20, True, "if: github.event_name == 'push'")
    assert f.message == (
        "makes job 'result', which a required check runs or waits for, conditional: if: was 'always()' at the "
        "merge base and is 'github.event_name == 'push'' now"
    )
    assert required_findings(new, allow=f"{CI} :: if: github.event_name == 'push'") == []


def test_removing_always_from_the_aggregate_fails() -> None:
    f = one(required_findings(CI_YML.replace("    if: always()\n", "")))
    assert "is '(none)' now" in f.message
    assert f.text == "if:"
    assert f.line == 18


def test_a_condition_on_a_job_the_aggregate_needs_fails() -> None:
    new = CI_YML.replace("  lint:\n    name: Lint\n", "  lint:\n    name: Lint\n    if: false\n")
    f = one(required_findings(new))
    assert "job 'lint'" in f.message
    assert "is 'false' now" in f.message
    assert f.line == 6


def test_a_condition_on_a_job_nothing_required_needs_passes() -> None:
    new = (
        CI_YML
        + "  docs:\n    name: Docs\n    if: false\n    runs-on: ubuntu-latest\n    steps:\n      - run: x\n"
    )
    assert required_findings(new) == []


def test_continue_on_error_on_a_required_job_fails_and_cannot_be_allowlisted() -> None:
    new = CI_YML.replace(
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make lint",
        "    runs-on: ubuntu-latest\n    continue-on-error: true\n    steps:\n      - run: make lint",
    )
    f = one(required_findings(new, allow=f"{CI} :: continue-on-error: true"))
    assert (f.line, f.allowlistable) == (7, False)
    assert f.message == "adds continue-on-error to job 'lint', which a required check runs or waits for"


@pytest.mark.parametrize("value", ["false", "${{ false }}"])
def test_continue_on_error_false_passes(value: str) -> None:
    new = CI_YML.replace(
        "      - run: make lint", f"      - run: make lint\n        continue-on-error: {value}"
    )
    if value == "false":
        assert required_findings(new) == []
    else:
        assert len(required_findings(new)) == 1


def test_a_condition_on_a_required_step_fails_and_may_be_allowlisted() -> None:
    new = CI_YML.replace(
        "      - run: make test", "      - run: make test\n        if: github.event_name == 'x'"
    )
    f = one(required_findings(new))
    assert (f.line, f.allowlistable, f.text) == (18, True, "if: github.event_name == 'x'")
    assert f.message == (
        "adds if on a step of job 'test', which a required check runs or waits for: if: github.event_name == 'x'"
    )
    assert required_findings(new, allow=f"{CI} :: if: github.event_name == 'x'") == []


def test_continue_on_error_on_a_required_step_fails() -> None:
    new = CI_YML.replace("      - run: make test", "      - run: make test\n        continue-on-error: true")
    f = one(required_findings(new, allow=f"{CI} :: continue-on-error: true"))
    assert (f.line, f.allowlistable) == (18, False)
    assert "continue-on-error: true" in f.message


def test_an_existing_step_condition_moved_passes() -> None:
    old = CI_YML.replace("      - run: make test", "      - run: make test\n        if: x")
    new = CI_YML.replace(
        "      - uses: actions/checkout@v5", "      - uses: actions/checkout@v5\n        if: x"
    )
    assert required_findings(new, old=old) == []
    twice = old.replace(
        "      - uses: actions/checkout@v5", "      - uses: actions/checkout@v5\n        if: x"
    )
    assert len(required_findings(twice, old=old)) == 1


def test_dropping_a_needed_job_fails() -> None:
    f = one(required_findings(CI_YML.replace("needs: [lint, test]", "needs: [test]")))
    assert f.message == "the required check 'CI result' no longer runs or waits for job 'lint'"
    assert f.line == 21


def test_needs_as_a_single_string_and_transitive_needs() -> None:
    old = CI_YML.replace("needs: [lint, test]", "needs: test").replace(
        "    strategy:", "    needs: lint\n    strategy:"
    )
    assert required_findings(old, old=old) == []
    f = one(required_findings(old.replace("    needs: lint\n", ""), old=old, required=["CI result"]))
    assert "no longer runs or waits for job 'lint'" in f.message


def test_required_checks_not_produced_at_the_merge_base_are_ignored() -> None:
    assert required_findings(CI_YML, old="jobs: {}\n", required=["CI result"]) == []


def test_without_a_required_list_the_rule_is_skipped() -> None:
    assert check({CI: CI_YML}, {CI: ""}, required=None) == []


def test_check_names_fill_the_matrix() -> None:
    job = {
        "name": "T (${{ matrix.os }}, ${{ matrix.py }}, ${{ matrix.unknown }})",
        "strategy": {
            "matrix": {
                "os": ["linux", "mac"], "py": [3.12, True],
                "exclude": [{"os": "mac", "py": True}],
                "include": [{"os": "linux", "extra": 1}, {"os": "win", "py": "3.12"}, "junk"],
            }
        },
    }  # fmt: skip
    assert r.check_names("t", job) == [
        "T (linux, 3.12, ${{ matrix.unknown }})",
        "T (linux, true, ${{ matrix.unknown }})",
        "T (mac, 3.12, ${{ matrix.unknown }})",
        "T (win, 3.12, ${{ matrix.unknown }})",
    ]
    assert r.matrix_combos(job)[0] == {"os": "linux", "py": "3.12", "extra": "1"}
    assert r.check_names("lint", {}) == ["lint"]
    assert r.check_names("x", {"name": "A ${{ matrix.v }}"}) == ["A ${{ matrix.v }}"]
    assert r.check_names(
        "x", {"name": "A ${{ matrix.v }}", "strategy": {"matrix": "${{ fromJSON(x) }}"}}
    ) == ["A ${{ matrix.v }}"]
    assert r.check_names(
        "x", {"name": "A ${{ matrix.v }}", "strategy": {"matrix": {"include": [{"v": 1}, {"v": 1}]}}}
    ) == ["A 1"]


def test_workflows_reads_only_top_level_workflow_files() -> None:
    files = {
        CI: CI_YML,
        ".github/workflows/a.yaml": "jobs:\n  x: {}\n",
        ".github/workflows/sub/b.yml": CI_YML,
        ".github/workflows/c.txt": CI_YML,
        ".github/workflows/bad.yml": "jobs: [\n",
        ".github/workflows/list.yml": "- 1\n",
        ".github/workflows/nojobs.yml": "jobs: 3\n",
        ".github/workflows/big.yml": "#" * (r.MAX_PARSE_BYTES + 1),
    }
    flows = r.workflows(Snapshot.of(files))
    assert [w.path for w in flows] == [".github/workflows/a.yaml", CI]
    assert list(flows[1].jobs) == ["lint", "test", "result"]


def test_closure_ignores_unknown_and_repeated_needs() -> None:
    wf = r.Workflow(CI, "", {"a": {"needs": ["b", "c", "zz"]}, "b": {"needs": "c"}, "c": {"needs": ["a"]}})
    assert r.closure(wf, "a") == ["a", "b", "c"]
    assert r.closure(wf, "missing") == []


def test_job_line_finds_jobs_keys_and_steps() -> None:
    text = (
        "jobs:\n  a:\n    if: x\n    steps:\n      - if: y\n        run: z\n      - if: w\n  b:\n    run: 1\n"
    )
    assert r._job_line(text, "a") == 2
    assert r._job_line(text, "a", "if") == 3
    assert r._job_line(text, "a", "if", "w", step=True) == 7
    assert r._job_line(text, "a", "if", "nothing", step=True) == 5
    assert r._job_line(text, "a", "needs") == 2
    assert r._job_line(text, "b", "if") == 8
    assert r._job_line(text, "zz") == 0
    assert r._job_line("jobs:\n  a:\n", "a", "if") == 2
    assert r._job_line("jobs:\n  a:\n    # c\n  # d\n    if: x\n", "a", "if") == 5


@pytest.mark.parametrize(
    ("value", "truthy"),
    [(None, False), (False, False), ("false", False), (" False ", False), (True, True), ("${{ x }}", True)],
)
def test_truthy(value: object, truthy: bool) -> None:
    assert r._truthy(value) is truthy


# Running it --------------------------------------------------------------------------------------------------


def test_findings_are_deduplicated_across_required_checks() -> None:
    new = CI_YML.replace("      - run: make test", "      - run: make test\n        continue-on-error: true")
    found = required_findings(new, required=["CI result", "Test (Python 3.12)", "Test (Python 3.13)"])
    assert len(found) == 1


def test_parse_name_status() -> None:
    raw = "M\0a.py\0A\0b.py\0D\0c.py\0R100\0d.py\0e.py\0C075\0f.py\0g.py\0T\0h\0"
    assert r.parse_name_status(raw) == [
        Change("a.py", "a.py"), Change(None, "b.py"), Change("c.py", None), Change("d.py", "e.py"),
        Change(None, "g.py"), Change("h", "h"),
    ]  # fmt: skip
    assert r.parse_name_status("") == []


def test_changes_between() -> None:
    assert r.changes_between({"a": "1", "b": "2", "c": "3"}, {"a": "1", "b": "x", "d": "4"}) == [
        Change("b", "b"),
        Change("c", None),
        Change(None, "d"),
    ]


def git(repo: Path, *args: str) -> str:
    """git in a throwaway repository, through the ratchet's own runner, with a fixed identity and no signing."""
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false")
    return r._git(repo, *identity, *args).decode().strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "Makefile").write_text(MAKEFILE)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text(TESTS)
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / CI).write_text(CI_YML)
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-q", "-m", "base")
    git(tmp_path, "checkout", "-q", "-b", "pr")
    return tmp_path


def commit(repo: Path, message: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def run_main(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    code = r.main(list(args), out)
    return code, out.getvalue()


def test_main_passes_a_harmless_change(repo: Path, tmp_path: Path) -> None:
    (repo / "README.md").write_text("hello\n")
    head = commit(repo, "readme")
    required = tmp_path / "required.txt"
    required.write_text("CI result\n\n  Lint  \n")
    code, out = run_main(
        "--repo", str(repo), "--base", "main", "--head", head, "--required-checks", str(required)
    )
    assert code == 0
    assert out == "The Trusted gate found nothing that weakens main's checks.\n"


def test_main_reports_each_finding_with_annotations(repo: Path) -> None:
    (repo / "Makefile").write_text(MAKEFILE.replace("85", "90"))
    (repo / "src.py").write_text(f"x = 1  {NOQA}\n")
    (repo / "tests" / "test_x.py").rename(repo / "tests" / "test_y.py")
    commit(repo, "weaken")
    code, out = run_main("--repo", str(repo), "--base", "main", "--head", "HEAD", "--github")
    assert code == 1
    lines = out.splitlines()
    assert lines[0] == "Required checks: not checked (no --required-checks file given)."
    assert f"FAIL [escape hatch] src.py:1: adds a noqa comment: x = 1  {NOQA}" in lines
    assert f"::error file=src.py,line=1,title=Trusted gate::adds a noqa comment: x = 1  {NOQA}" in lines
    assert lines[-1] == "The Trusted gate found 1 problem with this change: each weakens main's checks."


def test_main_compares_with_the_merge_base_not_mains_tip(repo: Path) -> None:
    git(repo, "checkout", "-q", "main")
    (repo / "Makefile").write_text(MAKEFILE.replace("85", "95"))
    commit(repo, "main raises the floor")
    git(repo, "checkout", "-q", "pr")
    (repo / "x.txt").write_text("x\n")
    head = commit(repo, "unrelated")
    assert run_main("--repo", str(repo), "--base", "main", "--head", head)[0] == 0


def test_main_reads_the_allowlist_from_the_change_and_lists_what_it_adds(repo: Path) -> None:
    """An entry lands with the change that needs it (G1 of the gate audit), and the summary names it."""
    line = f"x = 1  {NOQA}"
    git(repo, "checkout", "-q", "pr")
    (repo / "src.py").write_text(line + "\n")
    without = commit(repo, "use it")
    assert run_main("--repo", str(repo), "--base", "main", "--head", without)[0] == 1
    (repo / ".github").mkdir(exist_ok=True)
    (repo / ".github" / "ratchet-allowlist.txt").write_text(f"src.py :: {line}\n")
    with_entry = commit(repo, "allow it")
    code, text = run_main("--repo", str(repo), "--base", "main", "--head", with_entry)
    assert code == 0
    assert "This change allows 1 new line (.github/ratchet-allowlist.txt):" in text
    assert f"  allowed: src.py :: {line}" in text


def test_main_fails_closed_when_git_cannot_answer(repo: Path, tmp_path: Path) -> None:
    code, out = run_main("--repo", str(repo), "--base", "main", "--head", "no-such-ref")
    assert code == 2
    assert out.startswith("The Trusted gate could not check this change, so it fails: git rev-parse failed: ")
    code, out = run_main(
        "--repo",
        str(repo),
        "--base",
        "main",
        "--head",
        "HEAD",
        "--required-checks",
        str(tmp_path / "missing"),
    )
    assert code == 2
    code, out = run_main("--repo", str(tmp_path / "nowhere"), "--base", "main", "--head", "HEAD")
    assert code == 2


def test_main_fails_closed_on_unrelated_histories(repo: Path) -> None:
    git(repo, "checkout", "-q", "--orphan", "other")
    (repo / "a.txt").write_text("a\n")
    head = commit(repo, "orphan")
    code, out = run_main("--repo", str(repo), "--base", "main", "--head", head)
    assert code == 2
    assert "git merge-base failed" in out


def test_git_snapshot_reads_files_and_lists_paths(repo: Path) -> None:
    snap = r.git_snapshot(repo, git(repo, "rev-parse", "HEAD"))
    assert snap.read("Makefile") == MAKEFILE
    assert snap.read("missing.txt") is None
    assert snap.paths == [CI, "Makefile", "tests/test_x.py"]


def test_git_changes_detects_renames(repo: Path) -> None:
    base = git(repo, "rev-parse", "HEAD")
    (repo / "tests" / "test_x.py").rename(repo / "tests" / "test_z.py")
    (repo / "Makefile").unlink()
    (repo / "new.txt").write_text("n\n")
    (repo / "caf\udce9.txt").write_text("latin-1 name\n")
    head = commit(repo, "move")
    # Rename detection must come from -M, not the repository's config; and the commits, not the worktree, count.
    git(repo, "config", "diff.renames", "false")
    git(repo, "checkout", "-q", base)
    assert r.git_changes(repo, base, head) == [
        Change("Makefile", None),
        Change(None, "caf�.txt"),
        Change(None, "new.txt"),
        Change("tests/test_x.py", "tests/test_z.py"),
    ]


def test_commit_refuses_what_is_not_a_commit(repo: Path) -> None:
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    with pytest.raises(r.GitError):
        r._commit(repo, tree)
    with pytest.raises(r.GitError, match="git rev-parse failed"):
        r._commit(repo, "--output=x")


def test_git_ignores_hook_variables(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q", "-b", "main")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    monkeypatch.setenv("PATH_KEPT", "1")
    assert "PATH_KEPT" in r.git_env()
    assert not any(k.startswith("GIT_") for k in r.git_env())
    assert r.git_snapshot(repo, "HEAD").read("Makefile") == MAKEFILE


def test_read_required() -> None:
    assert r.read_required(None) is None


# The workflow ------------------------------------------------------------------------------------------------


def test_the_workflow_runs_mains_copy_read_only_with_no_secret() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(text)
    assert set(wf[True]) == {"pull_request_target"}  # no merge_group: main has no merge queue
    assert wf["concurrency"] == {
        "group": "trusted-gate-${{ github.event.pull_request.number }}",
        "cancel-in-progress": True,
    }
    assert wf[True]["pull_request_target"]["branches"] == ["main"]
    assert wf["permissions"] == {}
    (job,) = wf["jobs"].values()
    assert job["name"] == "Trusted gate"
    assert job["permissions"] == {"contents": "read"}
    assert "secrets." not in text
    for unsafe in (
        "head.ref",
        "head_ref",
        ".title",
        ".body",
        "head.repo",
    ):
        assert unsafe not in text, unsafe
    # The pull request's head SHA appears once: as the fetch step's HEAD_SHA, which the step checks is 40 hex
    # characters and fetches as git objects. Never as a checkout ref (below) or anywhere else.
    assert text.count("github.event.pull_request.head.sha") == 1
    checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1
    assert checkouts[0]["with"]["persist-credentials"] is False
    assert "head" not in checkouts[0]["with"]["ref"]
    # main's tip when the run starts on pull_request_target (github.sha).
    assert checkouts[0]["with"]["ref"] == "${{ github.sha }}"
    fetch = next(s for s in job["steps"] if s.get("name") == "Fetch the pull request's commit as data")
    assert fetch["env"]["BASE_SHA"] == checkouts[0]["with"]["ref"]
    assert fetch["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert '[[ "${sha}" =~ ^[0-9a-f]{40}$ ]]' in fetch["run"]
    assert "if" not in job
    lookup = next(s for s in job["steps"] if s.get("name") == "Read the required checks from main's ruleset")
    assert '[ -s "${RUNNER_TEMP}/required-checks.txt" ]' in lookup["run"]
    setup = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("astral-sh/setup-uv@"))
    assert setup["with"]["enable-cache"] is False
    # The gate's uv and Python come from main's checkout, never from this file (#1031): uv's version is the output of
    # the step that reads .uv-version, nothing here overrides .python-version, and the download is checksum-verified.
    read = next(s for s in job["steps"] if s.get("id") == "uv")
    assert 'version="$(cat .uv-version)"' in read["run"]
    assert job["steps"].index(read) < job["steps"].index(setup)
    assert setup["with"]["version"] == "${{ steps.uv.outputs.version }}"
    assert not {"version-file", "python-version"} & set(setup["with"])
    assert setup["with"]["require-checksums"] is True
    assert "UV_PYTHON" not in text
    python = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    requires = re.search(
        r'^requires-python = "==([\d.]+)\.\*"$', (ROOT / "uv.lock").read_text(encoding="utf-8"), re.M
    )
    assert requires and python == requires.group(1)  # main's Python is the one its lock is resolved for
    for step in job["steps"]:
        if "uses" in step:
            assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"]), step["uses"]
    run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "${{" not in run
    assert "health_data_registry.ratchet" in run
    assert "--required-checks" in run
    assert "--locked" in run


def _repo_kind(root: Path) -> Callable[[str], str | None]:
    """'file', 'dir' or None for a repo-relative path in the checkout at root."""

    def kind(rel: str) -> str | None:
        path = root / rel
        return "file" if path.is_file() else "dir" if path.is_dir() else None

    return kind


def allowlist_problems(text: str, kind: Callable[[str], str | None]) -> list[str]:
    """Why each entry of an allowlist is malformed, one line per problem; [] when every entry is well-formed.

    An entry parses as `path :: line`. Its path is a plain repo-relative path whose top-level directory (or file)
    exists in the checkout, which runs through no file, and which is a file if it exists at all: an entry may name
    a file that a later pull request adds, or a removed test's path at the merge base, so a typo below the top level
    is not caught. A comment with text stands above it in its own block (lines between blank lines). The header is
    the run of comment lines that opens the file (after any blank lines) and ends at the first blank or other line;
    it is never an entry's reason, so an entry whose block starts in the header is told to leave a blank line.
    """
    problems = []
    lines = text.splitlines()
    first = next((i for i, raw in enumerate(lines) if raw.strip()), len(lines))
    header_end = next(
        (i for i in range(first, len(lines)) if not lines[i].strip().startswith("#")), len(lines)
    )  # lines[first:header_end] is the header; numbering below is 1-based
    reason = False
    in_header_block = first < header_end
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line:
            reason = False
            in_header_block = (
                in_header_block and number <= first
            )  # blank lines before the header keep it open
            continue
        if line.startswith("#"):
            reason = reason or (number > header_end and line.lstrip("#").strip() != "")
            continue
        entries = r.parse_allowlist(line)
        if len(entries) != 1:
            problems.append(f"line {number}: does not parse as `path :: line`")
            continue
        ((path, _),) = entries
        parts = path.split("/")
        through = next(
            ("/".join(parts[:i]) for i in range(1, len(parts)) if kind("/".join(parts[:i])) == "file"), None
        )
        if path.startswith("/") or "\\" in path or any(p in ("", ".", "..") or p != p.strip() for p in parts):
            problems.append(f"line {number}: {path} is not a plain repo-relative path")
        elif kind(parts[0]) is None:
            problems.append(
                f"line {number}: {path} names no file in this repository ({parts[0]} does not exist)"
            )
        elif through is not None:
            problems.append(f"line {number}: {path} runs through {through}, which is a file, not a directory")
        elif kind(path) == "dir":
            problems.append(f"line {number}: {path} is a directory, not a file")
        if not reason and in_header_block:
            problems.append(
                f"line {number}: no comment above the entry says why: the comments right above it are part of the "
                "file's header; put a blank line after the header, then the entry's own comment"
            )
        elif not reason:
            problems.append(f"line {number}: no comment above the entry says why")
    return problems


ALLOWLIST_NEXT_STEP = (
    "Fix or remove each entry named above in a pull request that changes only .github/ratchet-allowlist.txt, "
    "merge it, then run this pull request's checks again (docs/dev/README.md#the-trusted-gate)."
)


def test_every_allowlist_entry_is_well_formed() -> None:
    # Under mutmut the suite runs in mutants/; read the checkout's own allowlist.
    source = ROOT.parent if ROOT.name == "mutants" else ROOT
    text = (source / r.ALLOWLIST).read_text(encoding="utf-8")
    problems = allowlist_problems(text, _repo_kind(source))
    assert problems == [], "\n".join([*problems, ALLOWLIST_NEXT_STEP])


ALLOWLIST_HEADER = "# The Trusted gate's allowlist.\n#\n# Say why in a comment above each entry.\n"
REPO = {"src": "dir", "src/a.py": "file", "tests": "dir", "Makefile": "file", ".github": "dir"}


def test_an_allowlist_with_no_entries_is_well_formed() -> None:
    assert allowlist_problems(ALLOWLIST_HEADER, REPO.get) == []
    assert allowlist_problems("", REPO.get) == []


def test_an_allowlist_with_reasoned_entries_is_well_formed() -> None:
    text = (
        f"{ALLOWLIST_HEADER}\n"
        "# PR #1: SQL built from quoted identifiers.\n"
        f'src/a.py :: row = con.execute(f"SELECT 1 FROM {{t}}")  {NOQA}: S608\n'
        f"src/new/b.py :: except Exception as e:  {NOQA}: BLE001\n"
        "\n"
        "# PR #2: the old test is replaced by three.\n"
        "tests/test_gone.py :: def test_old\n"
        "Makefile :: x\n"
    )
    assert allowlist_problems(text, REPO.get) == []


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        ("# why\nsrc/a.py x", "does not parse"),
        ("# why\n :: x", "does not parse"),
        ("# why\nsrc/a.py :: ", "does not parse"),
        ("# why\n/etc/passwd :: x", "not a plain repo-relative path"),
        ("# why\nsrc/../a.py :: x", "not a plain repo-relative path"),
        ("# why\nsrc//a.py :: x", "not a plain repo-relative path"),
        ("# why\nsrc\\a.py :: x", "not a plain repo-relative path"),
        ("# why\nscr/a.py :: x", "names no file in this repository (scr does not exist)"),
        ("# why\nsrc :: x", "is a directory, not a file"),
        ("# why\nMakefile/x :: y", "runs through Makefile, which is a file"),
        ("# why\nsrc/a.py/b.py :: y", "runs through src/a.py, which is a file"),
        ("src/a.py :: x", "no comment above the entry says why"),
        ("#\nsrc/a.py :: x", "no comment above the entry says why"),
        ("# why\n\nsrc/a.py :: x", "no comment above the entry says why"),
    ],
)
def test_a_malformed_allowlist_entry_is_named(entry: str, problem: str) -> None:
    problems = allowlist_problems(f"{ALLOWLIST_HEADER}\n{entry}\n", REPO.get)
    assert len(problems) == 1, problems
    assert problems[0].startswith(f"line {ALLOWLIST_HEADER.count(chr(10)) + entry.count(chr(10)) + 2}: ")
    assert problem in problems[0]


HEADER_BLOCK_PROBLEM = (
    "no comment above the entry says why: the comments right above it are part of the file's header; put a blank "
    "line after the header, then the entry's own comment"
)


@pytest.mark.parametrize(
    ("text", "line"),
    [
        (f"{ALLOWLIST_HEADER}src/a.py :: x\n", 4),
        # A reason appended straight under the header is still in the header's block: say so, not "no comment".
        (f"{ALLOWLIST_HEADER}# PR #1: why\nsrc/a.py :: x\n", 5),
        # Blank lines before the header don't turn the header into a reason.
        (f"\n\n{ALLOWLIST_HEADER}src/a.py :: x\n", 6),
    ],
)
def test_the_header_is_no_reason_for_an_entry(text: str, line: int) -> None:
    assert allowlist_problems(text, REPO.get) == [f"line {line}: {HEADER_BLOCK_PROBLEM}"]


def test_an_entry_after_a_blank_line_under_a_leading_blank_header_is_well_formed() -> None:
    assert allowlist_problems(f"\n{ALLOWLIST_HEADER}\n# PR #1: why\nsrc/a.py :: x\n", REPO.get) == []


def test_an_allowlist_that_opens_with_an_entry_has_no_header_to_blame() -> None:
    assert allowlist_problems("src/a.py :: x\n", REPO.get) == ["line 1: no comment above the entry says why"]


def test_a_new_pyproject_is_compared_with_nothing() -> None:
    found = check({}, {"pyproject.toml": '[tool.ruff.lint]\nignore = ["E1"]\n'})
    f = one([x for x in found if x.rule == "escape hatch"])
    assert (f.line, f.message) == (2, "relaxes a check: ruff ignore gains E1")


def test_dropping_an_enabled_mypy_error_code_fails() -> None:
    old = PYPROJECT.replace("strict = true", 'strict = true\nenable_error_code = ["ignore-without-code"]')
    f = one(toml_findings(PYPROJECT, old=old))
    assert f.message == "relaxes a check: mypy enable_error_code no longer has ignore-without-code"


def test_job_line_skips_blank_lines_in_a_block() -> None:
    assert r._job_line("jobs:\n  a:\n    name: x\n\n    if: y\n", "a", "if") == 5


# Edges found by mutation testing ----------------------------------------------------------------------------


def test_job_line_stops_at_the_next_job_and_matches_collapsed_spaces() -> None:
    text = "jobs:\n  a:\n    name: x\n  b:\n    if: y\n"
    assert r._job_line(text, "a", "if") == 2
    steps = "jobs:\n  a:\n    steps:\n      - if: p\n      - if: a  ==  b\n"
    assert r._job_line(steps, "a", "if", "a == b", step=True) == 5


def test_items_sort_dict_keys() -> None:
    assert r._items([{"b": 1, "a": 2}]) == ['{"a": 2, "b": 1}']


def test_thresholds_keep_their_names() -> None:
    assert set(r.thresholds("_PRIVATE_FLOOR = 3\nFLOOR_ = 4\n")) == {"_private_floor", "floor_"}


def test_parse_size_limits_are_inclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(r, "MAX_PARSE_BYTES", 10)
    assert r._parse_toml("a = 1     ") == {"a": 1}
    assert r._parse_toml("a = 1      ") == "too large to check"
    assert r.load_workflow("w.yml", "jobs: {a: {}}"[:10]) is None
    assert r.load_workflow("w.yml", "jobs: {a: {}}"[:10] + "x") is None
    monkeypatch.setattr(r, "MAX_PARSE_BYTES", 13)
    assert r.load_workflow("w.yml", "jobs: {a: {}}") is not None
    assert r.load_workflow("w.yml", "jobs: {a: {}} ") is None
    assert r.load_workflow("w.yml", None) is None


def test_an_unreadable_toml_says_why() -> None:
    f = one(toml_findings("[tool.ruff\n"))
    assert "None" not in f.message
    assert "line 1" in f.message


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ("[lint]\n", '[lint]\nextend-select = ["B"]\n', None),
        ('[lint]\nextend-select = ["B"]\n', "[lint]\n", "ruff extend-select no longer has B"),
        ("", 'exclude = ["x"]\n', "ruff exclude gains x"),
        ("", 'extend-exclude = ["y"]\n', "ruff extend-exclude gains y"),
        ("", '[lint.extend-per-file-ignores]\n"a: b/*.py" = ["S1"]\n', "ruff extend-per-file-ignores gains a: b/*.py: S1"),
    ],
)  # fmt: skip
def test_more_ruff_keys(old: str, new: str, message: str | None) -> None:
    found = toml_findings(new, "ruff.toml", old)
    assert [f.message.removeprefix("relaxes a check: ") for f in found] == ([message] if message else [])
    if message and "per-file" in message:
        assert found[0].line == 2


@pytest.mark.parametrize(
    ("old", "new", "messages"),
    [
        ("ignore_errors = false", "ignore_errors = true", ["mypy ignore_errors turned on"]),
        ("", 'follow_imports = "silent"', ["mypy follow_imports = silent"]),
        ('follow_imports = "skip"', 'follow_imports = "skip"\ncache_dir = "skip"', []),
        ('disable_error_code = ["a"]', 'disable_error_code = ["a", "b"]', ["mypy disable_error_code gains b"]),
        ('enable_error_code = ["a", "b"]', 'enable_error_code = ["a"]', ["mypy enable_error_code no longer has b"]),
        ('exclude = ["x"]', 'exclude = ["x", "y"]', ["mypy exclude gains y"]),
    ],
)  # fmt: skip
def test_more_mypy_keys(old: str, new: str, messages: list[str]) -> None:
    base = "[tool.mypy]\n" + old + "\n"
    found = toml_findings("[tool.mypy]\n" + new + "\n", old=base)
    assert [f.message.removeprefix("relaxes a check: ") for f in found] == messages
    for f in found:
        assert f.line > 1


def test_overrides_name_their_modules_and_add_to_the_top_level() -> None:
    new = PYPROJECT.replace("strict = true", "strict = false") + (
        '\n[[tool.mypy.overrides]]\nmodule = ["a", "b"]\nignore_errors = true\n'
        "\n[[tool.mypy.overrides]]\nignore_errors = true\n"
    )
    messages = sorted(f.message.removeprefix("relaxes a check: ") for f in toml_findings(new))
    assert messages == [
        "mypy override for ?: ignore_errors turned on",
        "mypy override for a, b: ignore_errors turned on",
        "mypy strict turned off",
    ]


def test_coverage_entries_already_there_are_not_reported() -> None:
    old = PYPROJECT.replace('source = ["pkg"]', 'source = ["pkg"]\nomit = ["a"]')
    assert toml_findings(old.replace('omit = ["a"]', 'omit = ["a"]\n'), old=old) == []
    f = one(toml_findings(old.replace('omit = ["a"]', 'omit = ["a", "b"]'), old=old))
    assert f.message == "relaxes a check: coverage run.omit gains b"


def test_toml_checks_every_changed_config() -> None:
    base = {"a.txt": "1", "pyproject.toml": "", "ruff.toml": "[broken\n"}
    head = {"a.txt": "2", "pyproject.toml": "[x\n", "ruff.toml": 'ignore = ["E1"]\n'}
    found = check(base, head, allow='ruff.toml :: ignore = ["E1"]')
    assert [(f.path, f.message[:20]) for f in found] == [("pyproject.toml", "could not read it to")]
    found = check(base, head)
    assert sorted(f.path for f in found) == ["pyproject.toml", "ruff.toml"]


def test_an_allowlisted_toml_line_does_not_hide_the_next() -> None:
    new = PYPROJECT.replace('ignore = ["E501"]', 'ignore = ["E501", "B008", "B009"]')
    found = toml_findings(new, allow='pyproject.toml :: select = ["E", "F", "S"]')
    assert len(found) == 2


def test_markers_check_every_changed_file() -> None:
    line = f"x = 1  {NOQA}"
    base = {"a.py": "", "b.png": "", "src/c.py": ""}
    head = {"b.png": f"\0{line}", "src/c.py": f"{line}\n{line}\n", "src/d.py": f"{line}\n"}
    found = check(base, head, allow=f"src/c.py :: {line}")
    assert [f.path for f in found] == ["src/d.py"]


def test_each_extra_copy_of_a_line_counts_once() -> None:
    line = f"x = 1  {NOQA}"
    found = check({"src/a.py": f"{line}\n{line}\n"}, {"src/a.py": f"{line}\n{line}\n{line}\n"})
    assert [f.line for f in found] == [3]


def test_thresholds_check_every_changed_file() -> None:
    base = {"src/a.py": "1", "Makefile": "A_FLOOR = 5\nB_FLOOR = 5\n"}
    head = {"src/a.py": "2", "Makefile": "\n", "scripts/x.sh": "C_FLOOR=1\n"}
    found = check(base, head)
    assert [(f.rule, f.path) for f in found] == [("threshold", "Makefile"), ("threshold", "Makefile")]


def test_closure_keeps_going_past_a_repeated_need() -> None:
    wf = r.Workflow(CI, "", {"a": {"needs": ["b", "b", "c"]}, "b": {}, "c": {}})
    assert r.closure(wf, "a") == ["a", "b", "c"]


def test_parse_name_status_without_a_trailing_nul() -> None:
    assert r.parse_name_status("M\0a.py") == [Change("a.py", "a.py")]


def test_findings_name_the_workflow_path() -> None:
    new = CI_YML.replace("needs: [lint, test]", "needs: [test]").replace(
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make lint",
        "    runs-on: ubuntu-latest\n    continue-on-error: true\n    if: x\n    steps:\n      - run: make lint\n"
        "        if: y",
    )
    found = required_findings(new, required=["Lint", "CI result"])
    assert {f.path for f in found} == {CI}
    assert len(found) == 4
    assert any("was '(none)'" in f.message for f in found)


def test_continue_on_error_already_there_passes() -> None:
    old = CI_YML.replace(
        "    runs-on: ubuntu-latest\n    steps:\n      - run: make lint",
        "    runs-on: ubuntu-latest\n    continue-on-error: true\n    steps:\n      - run: make lint",
    )
    assert required_findings(old, old=old) == []


def test_each_extra_copy_of_a_step_condition_counts_once() -> None:
    old = CI_YML.replace(
        "      - run: make test", "      - run: make test\n        if: x\n      - run: t2\n        if: x"
    )
    new = old + "      - run: t3\n        if: x\n"
    new = old.replace(
        "      - run: t2\n        if: x", "      - run: t2\n        if: x\n      - run: t3\n        if: x"
    )
    found = required_findings(new, old=old)
    assert len(found) == 1


def test_the_step_line_is_the_new_condition() -> None:
    old = CI_YML.replace("      - run: make test", "      - run: make test\n        if: a")
    new = old.replace("        if: a", "        if: a\n      - run: t2\n        if: b")
    f = one(required_findings(new, old=old))
    assert f.line == 20


def test_a_new_needed_job_with_a_condition_fails() -> None:
    # A skipped need skips the aggregate, and GitHub counts a skipped required check as passing.
    docs = "  docs:\n    name: Docs\n    if: false\n    runs-on: ubuntu-latest\n    steps:\n      - run: x\n"
    new = CI_YML.replace("needs: [lint, test]", "needs: [lint, test, docs]") + docs
    f = one(required_findings(new))
    assert (f.line, f.text, f.allowlistable) == (27, "if: false", True)
    assert f.message.startswith(
        "makes job 'docs', which a required check runs or waits for (newly), conditional"
    )
    # An existing job brought into the aggregate's needs is compared with nothing too.
    assert len(required_findings(new, old=CI_YML + docs)) == 1
    # Without a condition a new need passes.
    assert required_findings(new.replace("    if: false\n", "")) == []


def test_several_required_checks_are_each_compared() -> None:
    new = CI_YML.replace("name: Lint", "name: Lint2").replace("    if: always()\n", "")
    found = required_findings(new, required=["Lint", "CI result"])
    assert sorted(f.message[:30] for f in found) == [
        "makes job 'result', which a re",
        "removes or renames the require",
    ]


def test_the_matching_producer_is_compared_not_the_first() -> None:
    other = ".github/workflows/a.yml"
    old = {CI: CI_YML, other: CI_YML.replace("    if: always()\n", "    if: x\n")}
    head = {CI: CI_YML, other: old[other]}
    found = [f for f in check(old, head, required=["CI result"]) if f.rule == "required check"]
    assert found == []


def test_main_checks_required_checks_through_git(repo: Path, tmp_path: Path) -> None:
    (repo / CI).write_text(CI_YML.replace("name: CI result", "name: CI summary"))
    head = commit(repo, "rename")
    required = tmp_path / "required.txt"
    required.write_text("CI result\n")
    code, out = run_main(
        "--repo", str(repo), "--base", "main", "--head", head, "--required-checks", str(required)
    )
    assert code == 1
    assert "removes or renames the required check 'CI result'" in out


def test_check_sealed_message() -> None:
    f = one(check({"eval/sealed/a": "1"}, {"eval/sealed/a": "2"}))
    assert f.message == "changes the sealed blind sets in eval/sealed/; no pull request changes them"


# Workflow fixtures -------------------------------------------------------------------------------------------

NIGHTLY = ".github/workflows/mutation-nightly.yml"
NIGHTLY_YML = """name: Nightly mutation
on:
  schedule:
    - cron: "17 3 * * *"
  workflow_dispatch:
jobs:
  shards:
    name: Mutation (${{ matrix.shard }})
    strategy:
      matrix:
        shard: [1, 2]
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - run: |
          uv sync
          uv run python scripts/mutate_changed.py --all --shard ${{ matrix.shard }}
  verdict:
    needs: shards
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""
RELEASE = ".github/workflows/release.yml"
RELEASE_YML = """on:
  push:
    tags: ["v*"]
jobs:
  mutation-gate:
    runs-on: ubuntu-latest
    steps:
      - run: python scripts/release_gate.py --require nightly-mutation-green
  build:
    needs: mutation-gate
    runs-on: ubuntu-latest
    steps:
      - run: uv build
  pypi:
    needs: build
    runs-on: ubuntu-latest
    steps:
      - run: echo publish
"""


def mutation_findings(head: dict[str, str], allow: str = "") -> list[Finding]:
    base = {NIGHTLY: NIGHTLY_YML, RELEASE: RELEASE_YML}
    return [f for f in check(base, {**base, **head}, allow=allow) if f.rule == "mutation"]


def test_an_unchanged_or_harmless_change_to_the_mutation_workflows_passes() -> None:
    assert mutation_findings({}) == []
    assert mutation_findings({NIGHTLY: NIGHTLY_YML.replace("uv sync", "uv sync --locked")}) == []
    assert mutation_findings({NIGHTLY: NIGHTLY_YML.replace("shard: [1, 2]", "shard: [1, 2, 3]")}) == []
    assert mutation_findings({RELEASE: RELEASE_YML.replace("echo publish", "echo upload")}) == []


def test_a_removed_waiting_job_is_not_reported_as_waiting() -> None:
    new = RELEASE_YML.split("  pypi:")[0]
    assert mutation_findings({RELEASE: new}) == []


def test_load_workflow_reads_the_on_key() -> None:
    wf = r.load_workflow(NIGHTLY, NIGHTLY_YML)
    assert wf is not None
    assert wf.triggers["schedule"] == [{"cron": "17 3 * * *"}]
    quoted = r.load_workflow(NIGHTLY, NIGHTLY_YML.replace("\non:", '\n"on":'))
    assert quoted is not None
    assert quoted.triggers["schedule"] == [{"cron": "17 3 * * *"}]


# Fix round of #136 -------------------------------------------------------------------------------------------

SKIP_ENV = "SK" + "IP="
NO_CONFIG = "PRE_COMMIT_ALLOW_NO_CONF" + "IG"


def test_no_printed_line_can_read_as_a_workflow_command() -> None:
    path = "::stop-commands::x.py"
    found = check({}, {path: f"x = 1  {NOQA}\n"})
    f = one(found)
    for line in f.render().splitlines():
        assert not line.lstrip().startswith("::"), line
    assert f.render().splitlines()[-1] == f"    Allowlist entry: {path} :: x = 1  {NOQA}"


def test_a_symbolic_link_or_submodule_fails() -> None:
    head = Snapshot.of({"tests/conftest.py": "../docs/c.txt"}, {"tests/conftest.py": "120000"})
    found = r.check_links([Change(None, "tests/conftest.py")], Snapshot.of({}), head)
    f = one(found)
    assert (f.rule, f.path, f.allowlistable) == ("links", "tests/conftest.py", False)
    assert f.message.startswith("adds a symbolic link, which the gate cannot read through")
    assert "Next step: Commit the file itself, not a link to it." in f.render()
    sub = Snapshot.of({}, {"vendor/x": "160000"})
    assert "a submodule" in one(r.check_links([Change(None, "vendor/x")], Snapshot.of({}), sub)).message
    # A file turned into a link counts; a link already there, a plain file and a deletion do not.
    base = Snapshot.of({"Makefile": "x"})
    assert len(r.check_links([Change("Makefile", "Makefile")], base, head_mk := Snapshot.of(
        {"Makefile": "docs/mk.txt"}, {"Makefile": "120000"}))) == 1  # fmt: skip
    assert r.check_links([Change("Makefile", "Makefile")], head_mk, head_mk) == []
    assert r.check_links([Change("a", "a"), Change("b", None)], base, Snapshot.of({"a": "y"})) == []


def test_git_snapshot_reads_modes_and_fails_closed(repo: Path) -> None:
    (repo / "docs").mkdir()
    (repo / "docs" / "c.txt").write_text("text\n")
    (repo / "link.py").symlink_to("docs/c.txt")
    head = commit(repo, "link")
    snap = r.git_snapshot(repo, head)
    assert snap.modes == {"link.py": "120000"}
    assert snap.read("link.py") == "docs/c.txt"
    assert snap.read("missing.txt") is None
    git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor/sub")
    git(repo, "commit", "-q", "-m", "submodule")
    snap = r.git_snapshot(repo, git(repo, "rev-parse", "HEAD"))
    assert snap.modes["vendor/sub"] == "160000"
    assert snap.read("vendor/sub") is None
    code, out = run_main("--repo", str(repo), "--base", "main", "--head", "HEAD")
    assert code == 1
    assert "FAIL [links] link.py: adds a symbolic link" in out
    assert "FAIL [links] vendor/sub: adds a submodule" in out


def test_a_read_that_fails_for_a_listed_file_is_a_git_error(repo: Path, tmp_path: Path) -> None:
    snap = r.git_snapshot(repo, git(repo, "rev-parse", "HEAD"))
    blob = git(repo, "rev-parse", "HEAD:Makefile")
    obj = repo / ".git" / "objects" / blob[:2] / blob[2:]
    obj.chmod(0o644)
    obj.unlink()
    with pytest.raises(r.GitError, match="cat-file"):
        snap.read("Makefile")


def test_parse_ls_tree() -> None:
    raw = "100644 blob a\ta b.py\x00120000 blob b\tl\x00160000 commit c\ts\x00"
    assert r.parse_ls_tree(raw) == {"a b.py": "100644", "l": "120000", "s": "160000"}
    assert r.parse_ls_tree("") == {}


@pytest.mark.parametrize("path", ["Makefile", "scripts/x.sh", "conf/x.ini", "src/a.py", "docs/a.md"])
def test_a_nul_byte_in_a_script_or_config_fails(path: str) -> None:
    f = one(check({path: "x\n"}, {path: f"\tfalse {OR_TRUE}\n# \0\n"}))
    assert (f.rule, f.path, f.allowlistable) == ("escape hatch", path, False)
    assert f.message.startswith("holds a NUL byte")
    assert one(check({}, {path: "\0"})).message.startswith("holds a NUL byte")


def test_a_nul_byte_already_there_or_in_a_binary_passes() -> None:
    assert check({"Makefile": "\0a"}, {"Makefile": "\0b"}) == []
    assert check({"assets/x.png": "a"}, {"assets/x.png": "\0b"}) == []


@pytest.mark.parametrize(
    "name",
    ["${{ 'CI result' }}", "${{ format('CI {0}', 'result') }}", "Shard ${{ matrix.n }}"],
)
def test_a_job_name_the_gate_cannot_resolve_fails(name: str) -> None:
    job = (
        f"  fake:\n    name: \"{name}\"\n    strategy:\n      matrix:\n        n: ${{{{ fromJSON('[1]') }}}}\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: 'true'\n"
    )
    f = one(required_findings(CI_YML + job))
    assert (f.line, f.allowlistable) == (25, False)
    assert f.message.startswith("adds or renames job 'fake', whose check name")
    assert "Next step: Give the job a literal name" in f.render()
    # Already there at the merge base, or no required checks to protect: nothing to report.
    assert required_findings(CI_YML + job, old=CI_YML + job) == []
    assert [
        f for f in check({CI: CI_YML}, {CI: CI_YML + job}, required=[]) if f.rule == "required check"
    ] == []


def test_an_empty_required_checks_file_fails_closed(repo: Path, tmp_path: Path) -> None:
    empty = tmp_path / "required.txt"
    empty.write_text("\n  \n")
    with pytest.raises(ValueError, match="lists no required checks"):
        r.read_required(empty)
    code, out = run_main(
        "--repo", str(repo), "--base", "main", "--head", "HEAD", "--required-checks", str(empty)
    )
    assert code == 2
    assert "lists no required checks" in out
    assert out.rstrip().endswith("(docs/dev/README.md#when-the-gate-itself-is-wrong).")
    empty.write_text("CI result\n\n")
    assert r.read_required(empty) == ["CI result"]


@pytest.mark.parametrize(
    "path",
    ["mypy.ini", ".mypy.ini", "setup.cfg", "pytest.ini", "tox.ini", ".coveragerc", "ruff.toml",
     "src/health_data_registry/ruff.toml", "src/.ruff.toml", "tests/pytest.ini", "tests/pyproject.toml"],
)  # fmt: skip
def test_a_new_settings_file_beside_pyproject_fails(path: str) -> None:
    found = [
        f for f in check({}, {path: "[mypy]\nignore_errors = True\n"}) if f.message.startswith("adds or")
    ]
    f = one(found)
    assert (f.rule, f.path, f.allowlistable) == ("escape hatch", path, False)
    assert "Next step: Keep tool settings in pyproject.toml" in f.render()


def test_the_root_pyproject_and_an_existing_root_ruff_toml_are_compared_key_by_key() -> None:
    assert (
        r.check_side_configs([Change("pyproject.toml", "pyproject.toml"), Change(None, "pyproject.toml")])
        == []
    )
    assert r.check_side_configs([Change("ruff.toml", "ruff.toml"), Change("x", None)]) == []
    assert len(r.check_side_configs([Change("x.toml", "ruff.toml"), Change("setup.cfg", "setup.cfg")])) == 2


PYTEST_TOML = """\
[tool.pytest.ini_options]
testpaths = ["tests", "eval"]
addopts = "-q --strict-markers -m 'not network'"
norecursedirs = ["build"]
"""


@pytest.mark.parametrize(
    ("old", "new", "message", "line"),
    [
        ('testpaths = ["tests", "eval"]', 'testpaths = ["tests/integration", "eval"]', "pytest testpaths no longer has tests", 2),
        ("-m 'not network'", "-m 'not network and not slow'", "pytest addopts gains -m not network and not slow", 3),
        ("--strict-markers", "--strict-markers -k fast", "pytest addopts gains -k fast", 3),
        ("--strict-markers", "--strict-markers -p no:randomly", "pytest addopts gains -p no:randomly", 3),
        ("--strict-markers", "--strict-markers --lf", "pytest addopts gains --lf", 3),
        ('norecursedirs = ["build"]', 'norecursedirs = ["build", "tests/slow"]', "pytest norecursedirs gains tests/slow", 4),
        ('norecursedirs = ["build"]', 'norecursedirs = ["build"]\npython_files = ["check_*.py"]', "pytest python_files changes, which changes what is collected", 5),
    ],
)  # fmt: skip
def test_each_pytest_relaxation_fails(old: str, new: str, message: str, line: int) -> None:
    f = one(toml_findings(PYTEST_TOML.replace(old, new), old=PYTEST_TOML))
    assert (f.message, f.line, f.allowlistable) == (f"relaxes a check: {message}", line, True)


def test_pytest_changes_that_do_not_narrow_pass() -> None:
    new = PYTEST_TOML.replace("-q --strict-markers", "-q -n auto --strict-markers").replace(
        '["tests", "eval"]', '["tests", "eval", "tools"]'
    )
    assert toml_findings(new, old=PYTEST_TOML) == []


def test_pytest_filters() -> None:
    assert r._pytest_filters("-q -m 'not a' -k b --x -p") == ["-m not a", "-k b", "-p"]
    assert r._pytest_filters(["-m", "x", "--sw"]) == ["-m x", "--sw"]
    assert r._pytest_filters("-m 'unclosed") == ["-m 'unclosed"]
    assert r._pytest_filters(None) == []


@pytest.mark.parametrize(
    "line",
    ['\tuv run pytest -m "not network and not slow"', "\tpytest -k fast tests", "\tpytest -m=smoke"],
)
def test_a_pytest_filter_on_a_command_line_may_be_allowlisted(line: str) -> None:
    f = one(check({"Makefile": "x\n"}, {"Makefile": f"x\n{line}\n"}))
    assert (f.rule, f.allowlistable) == ("escape hatch", True)
    assert f.message.startswith("adds a pytest -m or -k filter")
    assert check({"Makefile": "x\n"}, {"Makefile": "x\n\tpytest -n auto -q\n\techo -m\n"}) == []


@pytest.mark.parametrize(
    ("old", "new", "message", "line"),
    [
        ("[tool.coverage.run]\nbranch = true", "[tool.coverage.run]\nbranch = false", "coverage run.branch turned off", 2),
        ("[tool.coverage.run]\nbranch = true", "[tool.coverage.run]", "coverage run.branch turned off", 0),
        ("[tool.coverage.run]\nbranch = true", '[tool.coverage.run]\nbranch = true\ninclude = ["a/*"]', "coverage run.include gains a/*", 3),
        ("[tool.coverage.run]\nbranch = true", '[tool.coverage.run]\nbranch = true\n[tool.coverage.report]\npartial_branches = ["if x:"]', "coverage report.partial_branches gains if x:", 4),
    ],
)  # fmt: skip
def test_coverage_measurement_relaxations_fail(old: str, new: str, message: str, line: int) -> None:
    base = "[tool.coverage.run]\nbranch = true\n"
    f = one(toml_findings(base.replace(old, new), old=base))
    assert (f.message, f.line, f.allowlistable) == (f"relaxes a check: {message}", line, line > 0)


def test_a_removed_toml_key_is_not_located_on_another_line() -> None:
    old = '[tool.pytest.ini_options]\naddopts = "-q --strict-markers"\n\n[tool.mypy]\nstrict = true\n'
    f = one(toml_findings(old.replace("strict = true\n", ""), old=old))
    assert (f.line, f.text, f.allowlistable) == (0, "", False)
    assert "Next step: Restore the setting" in f.render()


def test_locate_toml() -> None:
    text = '[tool.a]\nx = 1\n"y" = "v"\n[tool.b]\nx = 2\nlint.x = 3\n[[tool.b.o]]\nz = ["q"]\n'
    assert r._locate_toml(text, "tool.b", "x") == (5, "x = 2")
    assert r._locate_toml(text, "tool.a", "y") == (3, '"y" = "v"')
    assert r._locate_toml(text, "tool.b", '"q"') == (8, 'z = ["q"]')
    assert r._locate_toml(text, "tool.a", '"q"') == (0, "")
    assert r._locate_toml(text, "", "z") == (8, 'z = ["q"]')
    assert r._locate_toml(text, "tool.c", "x") == (0, "")
    assert r._locate_toml("[tool.b]\nlint.w = 1\n", "tool.b", "w") == (2, "lint.w = 1")
    assert r._locate_toml("[tool.b]\nxw = 1\n", "tool.b", "w") == (0, "")


@pytest.mark.parametrize(
    "name", ["discovery_threshold", "recovery_floor", "covariate_threshold", "mutable_floor"]
)
def test_minimum_for_reads_whole_words(name: str) -> None:
    assert r.minimum_for(name) is None


@pytest.mark.parametrize(
    ("name", "floor"),
    [("coverage_floor", 85.0), ("min_cov", 85.0), ("mutmut_floor", 70.0), ("mutation", 70.0)],
)
def test_minimum_for_more_names(name: str, floor: float) -> None:
    assert r.minimum_for(name) == floor


@pytest.mark.parametrize(
    "line",
    [f"\t{SKIP_ENV}mypy,ruff git commit -m x", f"export {NO_CONFIG}=1", "\tgit -C repo commit -a" + "n -m x"],
)
def test_more_ways_around_the_hooks_fail(line: str) -> None:
    f = one(check({"Makefile": "x\n"}, {"Makefile": f"x\n{line}\n"}))
    assert (f.rule, f.allowlistable) == ("hooks", False)


@pytest.mark.parametrize(
    "line",
    [
        "\tgit cat-file commit HEAD | head -n 5",
        '\tgit log --format=%s "$commit" | tail -n 1',
        "\tgit commit -m x && head -n 1 f",
        "\tNO_SKIP=1 make",
    ],
)
def test_ordinary_git_commands_are_not_hook_bypasses(line: str) -> None:
    assert check({"Makefile": "x\n"}, {"Makefile": f"x\n{line}\n"}) == []


PRE_COMMIT_YML = """\
repos:
  - repo: local
    hooks:
      - id: ruff
      - id: mypy
      - {name: no id}
  - junk
"""


def test_removing_a_pre_commit_hook_fails_and_may_be_allowlisted() -> None:
    pc = r.PRE_COMMIT
    new = PRE_COMMIT_YML.replace("      - id: mypy\n", "")
    f = one(check({pc: PRE_COMMIT_YML}, {pc: new}))
    assert (f.rule, f.message, f.text, f.allowlistable) == (
        "hooks",
        "removes the pre-commit hook 'mypy'",
        "hook mypy",
        True,
    )
    assert check({pc: PRE_COMMIT_YML}, {pc: new}, main_allow=f"{pc} :: hook mypy") == []
    assert check({pc: PRE_COMMIT_YML}, {pc: new}, allow=f"{pc} :: hook mypy") != []  # not from the PR itself
    assert len(check({pc: PRE_COMMIT_YML}, {})) == 2
    assert check({pc: PRE_COMMIT_YML}, {pc: PRE_COMMIT_YML + "# moved\n"}) == []
    assert check({pc: "repos: ["}, {pc: ""}) == []
    f = one(check({pc: PRE_COMMIT_YML}, {pc: "repos: ["}))
    assert f.message == "could not read the pre-commit config to check its hooks"


def test_hook_ids() -> None:
    assert r.hook_ids(PRE_COMMIT_YML) == {"ruff": 1, "mypy": 1}
    assert r.hook_ids(None) == {}
    assert r.hook_ids("[]") == {}
    assert r.hook_ids("x" * (r.MAX_PARSE_BYTES + 1)) is None


def test_the_init_module_is_not_a_gate_file_and_tests_may_come_with_the_gate() -> None:
    """The gate is its module and its workflow (G4 of the gate audit); tests may change with them."""
    assert {"src/health_data_registry/ratchet.py", ".github/workflows/trusted-gate.yml"} == r.GATE_FILES
    assert check({}, {"src/health_data_registry/__init__.py": "x\n", "src/a.py": "y\n"}) == []
    assert check({}, {"src/health_data_registry/ratchet.py": "x\n", "tests/test_ratchet.py": "y\n"}) == []
    f = one(check({}, {"src/health_data_registry/ratchet.py": "x\n", "src/a.py": "y\n"}))
    assert f.rule == "gate files" and "tests, the allowlist, files under docs/" in f.message
    gate_and_allowlist = {"src/health_data_registry/ratchet.py": "x\n", r.ALLOWLIST: "# none\n"}
    assert [f.rule for f in check({}, gate_and_allowlist)] == []


def test_plural() -> None:
    assert (r.plural(1, "file"), r.plural(0, "file"), r.plural(2, "file")) == ("1 file", "0 files", "2 files")


# The gate audit's changes (G1, G11, G13) ---------------------------------------------------------------------


def test_the_allowlist_may_change_with_the_change_that_needs_it() -> None:
    line = f"x = 1  {NOQA}"
    allow = f"src/a.py :: {line}\n"
    head = {"src/a.py": line + "\n", r.ALLOWLIST: allow}
    assert (
        r.check(r.changes_between({}, head), Snapshot.of({}), Snapshot.of(head), Snapshot.of({}), None) == []
    )
    assert r.added_entries(Snapshot.of({}), Snapshot.of(head)) == [("src/a.py", line)]
    # Only the entries the change adds are listed, not the ones main already had.
    assert r.added_entries(Snapshot.of({r.ALLOWLIST: allow}), Snapshot.of(head)) == []


@pytest.mark.parametrize(
    ("path", "line", "counted"),
    [
        ("tests/test_a.py", "x = 1  # no" + "qa: S608", False),
        ("tests/test_a.py", "x = 1  # no" + "qa: S608, E501", False),
        ("tests/test_a.py", "x = f()  # type: ign" + "ore[arg-type]", False),
        ("tests/test_a.py", "x = 1  # no" + "qa", True),
        ("tests/test_a.py", "x = f()  # type: ign" + "ore", True),
        ("src/a.py", "x = 1  # no" + "qa: S608", True),
        ("src/a.py", "x = f()  # type: ign" + "ore[arg-type]", True),
        ("scripts/a.py", "x = 1  # no" + "qa: S608", True),
    ],
)
def test_in_tests_only_a_noqa_or_ignore_that_names_its_code_is_not_counted(
    path: str, line: str, counted: bool
) -> None:
    """G11 of the gate audit: a coded noqa or type-ignore in tests/ passes; a bare one, or any outside tests/, fails."""
    found = check({path: ""}, {path: line + "\n"})
    assert bool(found) is counted, [f.render() for f in found]


def test_a_skip_is_found_in_the_code_not_in_a_string() -> None:
    """G13 of the gate audit: skips are found in the syntax tree, so a string that names one is not a skip."""
    quoted = f'MESSAGE = "use {SKIP} sparingly"\n'
    assert check({"tests/test_a.py": ""}, {"tests/test_a.py": quoted}) == []
    real = f"import pytest\n\n\n{SKIP}\ndef test_a() -> None:\n    pass\n"
    f = one(check({"tests/test_a.py": ""}, {"tests/test_a.py": real}))
    assert (f.rule, f.line) == ("escape hatch", 4)
    for code in (
        "pytest." + "skip('x')",
        "pytest." + "xfail('x')",
        "pytest." + "importorskip('x')",
        "self." + "skipTest('x')",
        "pytestmark = pytest.mark." + "skipif(True, reason='x')",
        "from pytest import mark\n@mark." + "xfail\ndef test_b() -> None: ...",
        "import unittest\n@unittest." + "skipIf(True, 'x')\ndef test_c() -> None: ...",
    ):
        assert check({"tests/test_b.py": ""}, {"tests/test_b.py": code + "\n"}), code


def test_a_skip_in_a_file_that_does_not_parse_falls_back_to_the_line_pattern() -> None:
    broken = f"{SKIP}\ndef test_a(:\n"
    assert r.skip_lines(broken) is None
    f = one(check({"tests/test_a.py": ""}, {"tests/test_a.py": broken}))
    assert (f.rule, f.line) == ("escape hatch", 1)


def test_moving_a_skip_within_a_file_is_not_a_new_one() -> None:
    before = f"import pytest\n\n\n{SKIP}\ndef test_a() -> None:\n    pass\n"
    after = "import pytest\n\nX = 1\n\n" + before.split("\n", 3)[3]
    assert check({"tests/test_a.py": before}, {"tests/test_a.py": after}) == []


def _allowed(path: str, line: str) -> str:
    return f"{path} :: {line}\n"


def test_a_pull_request_cannot_allow_itself_a_conditional_required_job() -> None:
    """Required-check and hooks entries count only from main's allowlist (MAIN_ONLY_RULES)."""
    base = {
        ".github/workflows/ci.yml": "jobs:\n  result:\n    name: CI result\n    runs-on: x\n    steps: []\n"
    }
    head = {
        ".github/workflows/ci.yml": base[".github/workflows/ci.yml"].replace(
            "    runs-on", "    if: false\n    runs-on"
        )
    }
    entry = _allowed(".github/workflows/ci.yml", "if: false")
    own = dict(head, **{r.ALLOWLIST: entry})
    found = r.check(
        r.changes_between(base, head), Snapshot.of(base), Snapshot.of(own), Snapshot.of(base), ["CI result"]
    )
    assert [f.rule for f in found] == ["required check"]
    assert "in a pull request that changes nothing else, merge that first" in found[0].render()
    on_main = dict(base, **{r.ALLOWLIST: entry})
    assert (
        r.check(
            r.changes_between(base, head),
            Snapshot.of(base),
            Snapshot.of(head),
            Snapshot.of(on_main),
            ["CI result"],
        )
        == []
    )


def test_a_pull_request_cannot_allow_itself_a_removed_hook() -> None:
    config = "repos:\n  - repo: local\n    hooks:\n      - id: a\n      - id: b\n"
    base = {".pre-commit-config.yaml": config}
    head = {".pre-commit-config.yaml": config.replace("      - id: b\n", "")}
    own = dict(head, **{r.ALLOWLIST: _allowed(".pre-commit-config.yaml", "hook b")})
    found = r.check(
        r.changes_between(base, head), Snapshot.of(base), Snapshot.of(own), Snapshot.of(base), None
    )
    assert [f.rule for f in found] == ["hooks"]
    on_main = dict(base, **{r.ALLOWLIST: _allowed(".pre-commit-config.yaml", "hook b")})
    assert (
        r.check(
            r.changes_between(base, head), Snapshot.of(base), Snapshot.of(head), Snapshot.of(on_main), None
        )
        == []
    )


def test_other_findings_tell_the_author_to_add_the_entry_in_this_pull_request() -> None:
    f = one(check({"src/a.py": ""}, {"src/a.py": f"x = 1  {NOQA}\n"}))
    assert "in this pull request" in f.render() and "merge that first" not in f.render()


def test_the_new_entries_are_printed_as_fixed_text_annotated_and_summarized(tmp_path: Path) -> None:
    """A path or line from the pull request never starts a printed line, so an entry can't forge a workflow command;
    with --github each is a warning, and the job summary lists them too."""
    added = [("::stop-commands::x", "y"), ("src/a.py", f"x = 1  {NOQA}")]
    target = tmp_path / "summary.md"
    r.summarize_added(added, str(target))
    text = target.read_text(encoding="utf-8")
    assert "### This change allows 2 new lines" in text
    assert all(line.startswith(("###", "- allowed: ")) for line in text.splitlines() if line)
    r.summarize_added(added, None)  # outside Actions, nothing is written


def test_main_prints_each_new_entry_after_fixed_text_and_as_a_warning(repo: Path) -> None:
    line = f"x = 1  {NOQA}"
    git(repo, "checkout", "-q", "pr")
    (repo / "src.py").write_text(line + "\n")
    (repo / ".github").mkdir(exist_ok=True)
    (repo / ".github" / "ratchet-allowlist.txt").write_text(f"src.py :: {line}\n")
    head = commit(repo, "allow it")
    code, text = run_main("--repo", str(repo), "--base", "main", "--head", head, "--github")
    assert code == 0
    assert f"  allowed: src.py :: {line}" in text
    assert "::warning file=.github/ratchet-allowlist.txt,title=Allowlist entry added::src.py :: " in text
    assert not any(ln.lstrip().startswith("::") and "warning" not in ln for ln in text.splitlines())


@pytest.mark.parametrize(
    "line",
    [
        "x = 1  # no" + "qa: E501  # no" + "qa",
        "x = f()  # type: ign" + "ore[arg-type]  # type: ign" + "ore",
        "# ruff: no" + "qa: S608",
        "# flake8: no" + "qa: S608",
    ],
)
def test_in_tests_a_bare_directive_beside_a_coded_one_or_a_file_level_one_still_counts(line: str) -> None:
    assert check({"tests/test_a.py": ""}, {"tests/test_a.py": line + "\n"})


@pytest.mark.parametrize(
    "code",
    [
        "import pytest as pt\npt." + "skip('x')",
        "from pytest import " + "skip\nskip('x')",
        "from pytest import " + "skip as s\ns('x')",
        "from pytest import mark as m\n@m." + "skip\ndef test_a() -> None: ...",
        "from unittest import " + "skip\n@skip('x')\ndef test_b() -> None: ...",
        "def test_c(request) -> None:\n    request.node.add_marker('" + "skip')",
        "exec('import pytest; pytest." + "skip()')",
    ],
)
def test_aliased_and_named_skips_are_found(code: str) -> None:
    assert check({"tests/test_a.py": ""}, {"tests/test_a.py": code + "\n"}), code


def test_a_skip_after_a_form_feed_is_reported_on_its_own_line() -> None:
    code = f"import pytest\n\f\n{SKIP}\ndef test_a() -> None:\n    pass\n"
    f = one(check({"tests/test_a.py": ""}, {"tests/test_a.py": code}))
    assert f.text == SKIP and f.line == 3


# Rule 2: collection hooks (#1045) ----------------------------------------------------------------------------

HOOK = "def pytest_ignore_collect(collection_path, config):\n    return None\n"


def test_a_new_collection_hook_in_a_conftest_is_an_escape_hatch() -> None:
    f = one(check({}, {"tests/conftest.py": HOOK}))
    assert (f.rule, f.line, f.allowlistable) == ("escape hatch", 1, True)
    assert (
        f.text.startswith("collection hook pytest_ignore_collect ")
        and "adds the collection hook" in f.message
    )


def test_a_changed_collection_hook_is_one_too_but_not_a_reformatted_one() -> None:
    changed = HOOK.replace("return None", 'return "skip" in str(collection_path)')
    f = one(check({"tests/conftest.py": HOOK}, {"tests/conftest.py": changed}))
    assert "changes the collection hook pytest_ignore_collect" in f.message
    # Comments and blank lines are not in the syntax tree, so they change nothing the gate judges.
    reformatted = "# why it exists\n\n" + HOOK.replace(
        "    return None", "    # nothing to ignore\n    return None"
    )
    assert check({"tests/conftest.py": HOOK}, {"tests/conftest.py": reformatted}) == []


def test_a_hook_entry_allows_that_version_only() -> None:
    text = one(check({}, {"tests/conftest.py": HOOK})).text
    assert check({}, {"tests/conftest.py": HOOK}, allow=f"tests/conftest.py :: {text}") == []
    changed = HOOK.replace("return None", "return True")
    f = one(check({}, {"tests/conftest.py": changed}, allow=f"tests/conftest.py :: {text}"))
    assert f.text != text  # a new version needs an entry of its own


def test_only_conftest_hooks_and_only_collection_hooks_count() -> None:
    assert check({}, {"tests/test_x.py": HOOK}) == []
    assert check({}, {"tests/conftest.py": "def pytest_configure(config):\n    pass\n"}) == []
    every = "".join(f"def {name}(*a):\n    return None\n" for name in sorted(r.COLLECTION_HOOKS))
    assert {f.text.split()[2] for f in check({}, {"tests/sub/conftest.py": every})} == r.COLLECTION_HOOKS


def test_an_unparsable_conftest_fails_closed() -> None:
    f = one(check({}, {"tests/conftest.py": "def pytest_ignore_collect(:\n"}))
    assert f.rule == "escape hatch" and "could not be parsed" in f.message and not f.allowlistable


# Bypass regressions ------------------------------------------------------------------------------------------


def test_from_private_pytest_skip_import_is_found() -> None:
    code = "from _pytest.outcomes import " + "skip\n" + "def test_a() -> None:\n    " + "skip('x')\n"
    assert check({"tests/test_a.py": ""}, {"tests/test_a.py": code})


@pytest.mark.parametrize(
    "code",
    [
        "pytest_collection_modifyitems = lambda config, items: items.clear()\n",
        "from _helper import pytest_ignore_collect\n",
        'pytest_plugins = ["_stealth_plugin"]\n',
    ],
)
def test_non_def_conftest_collection_hooks_and_plugins_are_caught(code: str) -> None:
    findings = check({}, {"tests/conftest.py": code})
    assert findings and findings[0].rule == "escape hatch"


def test_required_check_workflow_trigger_narrowing_is_caught() -> None:
    base_wf = "on:\n  pull_request:\njobs:\n  ci:\n    name: CI result\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
    head_paths = base_wf.replace("  pull_request:\n", "  pull_request:\n    paths:\n      - nonexistent/**\n")
    head_ignore = base_wf.replace("  pull_request:\n", "  pull_request:\n    paths-ignore:\n      - '**'\n")
    head_dropped = base_wf.replace("  pull_request:\n", "  push:\n")
    for head_wf in (head_paths, head_ignore, head_dropped):
        findings = check({CI: base_wf}, {CI: head_wf}, required=["CI result"])
        assert findings and findings[0].rule == "required check"


@pytest.mark.parametrize(
    "override",
    [
        "        exclude: '.*'\n",
        "        files: '^$'\n",
        "        stages: [manual]\n",
    ],
)
def test_pre_commit_hook_neutralization_is_caught(override: str) -> None:
    base_cfg = "repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n"
    head_cfg = base_cfg + override
    findings = check({r.PRE_COMMIT: base_cfg}, {r.PRE_COMMIT: head_cfg})
    assert findings and findings[0].rule == "hooks"


def test_pre_commit_hook_entry_change_is_caught() -> None:
    base_cfg = "repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n"
    head_cfg = base_cfg.replace("uv run mypy", "true")
    findings = check({r.PRE_COMMIT: base_cfg}, {r.PRE_COMMIT: head_cfg})
    assert findings and findings[0].rule == "hooks"
    entry = f"{r.PRE_COMMIT} :: {findings[0].text}"
    assert check({r.PRE_COMMIT: base_cfg}, {r.PRE_COMMIT: head_cfg}, allow=entry)
    assert check({r.PRE_COMMIT: base_cfg}, {r.PRE_COMMIT: head_cfg}, main_allow=entry) == []


def test_from_private_pytest_importorskip_is_found() -> None:
    code = (
        "from _pytest.outcomes import "
        + "importorskip\n"
        + "def test_a() -> None:\n    "
        + "importorskip('x')\n"
    )
    assert check({"tests/test_a.py": ""}, {"tests/test_a.py": code})


def test_conftest_star_import_and_augmented_plugins_are_caught() -> None:
    assert check({}, {"tests/conftest.py": "from _helper import *\n"})
    base = 'pytest_plugins = ["_base"]\n'
    head = base + 'pytest_plugins += ["_extra"]\n'
    findings = check({"tests/conftest.py": base}, {"tests/conftest.py": head})
    assert findings and findings[0].rule == "escape hatch"


def test_trigger_widening_passes_and_narrowing_is_main_allowlistable() -> None:
    base_types = (
        "on:\n  pull_request:\n    types: [opened, synchronize, reopened]\n"
        "jobs:\n  ci:\n    name: CI result\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
    )
    wider_types = base_types.replace(
        "[opened, synchronize, reopened]", "[opened, synchronize, reopened, ready_for_review]"
    )
    assert check({CI: base_types}, {CI: wider_types}, required=["CI result"]) == []

    narrower_types = base_types.replace("[opened, synchronize, reopened]", "[opened, reopened]")
    f = one(check({CI: base_types}, {CI: narrower_types}, required=["CI result"]))
    assert f.rule == "required check" and f.allowlistable
    entry = f"{CI} :: {f.text}"
    assert check({CI: base_types}, {CI: narrower_types}, required=["CI result"], allow=entry)
    assert check({CI: base_types}, {CI: narrower_types}, required=["CI result"], main_allow=entry) == []

    base_ign = (
        "on:\n  pull_request:\n    paths-ignore: ['docs/**', 'README.md']\n"
        "jobs:\n  ci:\n    name: CI result\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
    )
    wider_ign = base_ign.replace("['docs/**', 'README.md']", "['docs/**']")
    assert check({CI: base_ign}, {CI: wider_ign}, required=["CI result"]) == []

    base_plain = "on:\n  pull_request:\njobs:\n  ci:\n    name: CI result\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n"
    for narrow in (
        base_plain.replace("  pull_request:\n", "  pull_request:\n    branches: [release]\n"),
        base_plain.replace("  pull_request:\n", "  pull_request:\n    branches-ignore: [main]\n"),
    ):
        assert check({CI: base_plain}, {CI: narrow}, required=["CI result"])


@pytest.mark.parametrize(
    "head_cfg",
    [
        "exclude: '.*'\nrepos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n",
        "files: '^$'\nrepos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n",
        "default_stages: [manual]\nrepos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n",
        "repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n        language: pygrep\n",
        "repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n        always_run: false\n",
        "repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n        pass_filenames: false\n",
        "repos:\n  - repo: https://evil.example/hooks\n    rev: v1\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n",
    ],
)
def test_pre_commit_top_level_and_hook_execution_changes_are_caught(head_cfg: str) -> None:
    base_cfg = "repos:\n  - repo: local\n    hooks:\n      - id: mypy\n        entry: uv run mypy\n"
    findings = check({r.PRE_COMMIT: base_cfg}, {r.PRE_COMMIT: head_cfg})
    assert findings and findings[0].rule == "hooks"
