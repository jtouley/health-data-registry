""".github/workflows/issue-triage.yml labels new issues for triage: what it must keep doing.

The workflow's script runs against a stub `gh` on PATH that serves the repository's labels and the issue's current
labels and records what would be posted. The forms in .github/ISSUE_TEMPLATE/ and the script's lists of the labels
each form may set are linked only by exact text, so a test checks they stay in step."""

from __future__ import annotations

import ast
import json
import os
import re
import runpy
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "issue-triage.yml"
TEMPLATES = ROOT / ".github" / "ISSUE_TEMPLATE"
LABELS = [
    *(
        f"area: {a}"
        for a in ("tools", "analysis", "routing", "places", "hosted", "contracts", "refresh", "ci")
    ),
    *(f"area: {a}" for a in ("dbt", "eval", "control-plane")),
    *(f"type: {t}" for t in ("bug", "data", "docs", "ci", "security", "enhancement", "question")),
    "priority: p0",
    "priority: p1",
    "priority: p2",
    "needs-triage",
]
STUB_GH = """\
import json, os, sys
args = sys.argv[2:]
if args[0] == "-X":
    with open(os.environ["STUB_POSTED"], "a", encoding="utf-8") as out:
        out.write(sys.stdin.read() + "\\n")
elif "/labels?" in args[-1]:
    print(json.dumps([[{"name": n} for n in json.loads(os.environ["STUB_LABELS"])]]))
elif os.environ.get("STUB_FAIL"):
    print("HTTP 403: Resource not accessible by integration", file=sys.stderr)
    sys.exit(1)
else:
    print(json.dumps({"labels": [{"name": n} for n in json.loads(os.environ["STUB_HAVE"])]}))
"""


def _script() -> str:
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    run = doc["jobs"]["label"]["steps"][0]["run"]
    match = re.search(r"<<'PY'\n(.*)\nPY\s*$", run, flags=re.S)
    assert match, "the step runs one quoted python heredoc"
    return match.group(1)


def _options(form: str, field: str) -> set[str]:
    doc = yaml.safe_load((TEMPLATES / form).read_text(encoding="utf-8"))
    for item in doc["body"]:
        if item.get("id") == field:
            return {option.split(" (", 1)[0] for option in item["attributes"]["options"]}
    raise AssertionError(f"{form} has no {field} field")


def _set(name: str) -> set[str]:
    """A label set the script defines: a set literal, or a union of other such sets."""
    assigned = {
        node.targets[0].id: node.value
        for node in ast.parse(_script()).body
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
    }

    def value(node: ast.expr) -> set[str]:
        if isinstance(node, ast.Name):
            return value(assigned[node.id])
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return value(node.left) | value(node.right)
        literal = ast.literal_eval(node)
        assert isinstance(literal, set)
        return {str(item) for item in literal}

    return value(assigned[name])


Triage = Callable[..., tuple[int, list[str], str]]


@pytest.fixture
def triage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> Triage:
    """Run the workflow's script in this process, with the stub gh first on PATH."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(f"#!{sys.executable}\n{STUB_GH}", encoding="utf-8")
    gh.chmod(0o755)
    script = tmp_path / "triage.py"
    script.write_text(_script(), encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("REPO", "owner/repo")

    def run(
        body: str, have: list[str], labels: list[str] = LABELS, fail: bool = False
    ) -> tuple[int, list[str], str]:
        event = tmp_path / "event.json"
        event.write_text(json.dumps({"issue": {"number": 7, "body": body, "labels": []}}), encoding="utf-8")
        posted = tmp_path / "posted"
        posted.write_text("", encoding="utf-8")
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
        monkeypatch.setenv("STUB_LABELS", json.dumps(labels))
        monkeypatch.setenv("STUB_HAVE", json.dumps(have))
        monkeypatch.setenv("STUB_POSTED", str(posted))
        if fail:
            monkeypatch.setenv("STUB_FAIL", "1")
        capfd.readouterr()
        code = 0
        try:
            runpy.run_path(str(script), run_name="__main__")
        except SystemExit as stop:
            code = int(stop.code or 0)
        out = capfd.readouterr()
        added = [
            name for line in posted.read_text().splitlines() if line for name in json.loads(line)["labels"]
        ]
        return code, added, out.out + out.err

    return run


def test_script_lists_match_the_forms() -> None:
    assert _set("CLINICIAN_AREAS") == _options("bug.yml", "area")
    assert _options("wrong-number.yml", "area") <= _set("CLINICIAN_AREAS")
    assert _set("TASK_AREAS") == _options("task.yml", "area")
    # type: security is offered but never taken from text: the maintainer sets it.
    assert _set("TASK_TYPES") == _options("task.yml", "type") - {"type: security"}


def test_bug_form_area_is_applied_and_later_text_cannot_override_it(triage: Triage) -> None:
    body = "### Area\n\narea: tools (an answer)\n\n### What happened\n\nIt broke.\n### Area\n\narea: control-plane"
    code, added, _ = triage(body, ["type: bug"])
    assert code == 0
    assert added == ["area: tools", "needs-triage"]


def test_bug_form_cannot_set_an_area_it_does_not_offer(triage: Triage) -> None:
    code, added, _ = triage("### Area\n\narea: control-plane\n\n### What happened\n\nx", ["type: bug"])
    assert code == 0
    assert added == ["needs-triage"]


def test_task_form_sets_type_and_area_but_never_security(triage: Triage) -> None:
    body = "### Type\n\ntype: ci (CI)\n\n### Area\n\narea: dbt (x)\n\n### What\n\n### Type\n\ntype: bug"
    assert triage(body, [])[1] == ["type: ci", "area: dbt", "needs-triage"]
    body = "### Type\n\ntype: security (x)\n\n### Area\n\narea: hosted (x)\n\n### What\n\nx"
    assert triage(body, [])[1] == ["area: hosted", "needs-triage"]


@pytest.mark.parametrize(
    "body",
    [
        "### Area\n\narea: hosted",  # a blank issue that copies the Bug form's layout without its label
        "Hello\n### Type\n\ntype: ci\n\n### Area\n\narea: ci",  # text before the first heading: not a form
    ],
)
def test_text_that_is_not_a_form_gets_only_needs_triage(triage: Triage, body: str) -> None:
    assert triage(body, [])[1] == ["needs-triage"]


def test_fully_labelled_issue_gets_nothing(triage: Triage) -> None:
    code, added, _ = triage("", ["type: bug", "area: tools", "priority: p1"])
    assert (code, added) == (0, [])


def test_wrong_number_form_priority_is_kept_and_not_added_twice(triage: Triage) -> None:
    form = yaml.safe_load((TEMPLATES / "wrong-number.yml").read_text(encoding="utf-8"))
    assert form["labels"] == ["type: bug", "priority: p1"]
    # Triage only posts labels, so the priority stays; with the form's area all three are there.
    code, added, _ = triage("### Area\n\narea: tools (x)\n\n### Question asked\n\nx", form["labels"])
    assert (code, added) == (0, ["area: tools"])


def test_missing_form_label_warns(triage: Triage) -> None:
    labels = [name for name in LABELS if name != "area: tools"]
    code, added, out = triage("### Area\n\narea: tools (x)\n\n### W\n\nx", ["type: bug"], labels)
    assert (code, added) == (0, ["needs-triage"])
    assert "::warning::" in out


def test_missing_needs_triage_label_fails_the_run(triage: Triage) -> None:
    code, added, out = triage("", [], [name for name in LABELS if name != "needs-triage"])
    assert code == 1
    assert added == []
    assert "::error::" in out


def test_gh_error_message_reaches_the_log(triage: Triage) -> None:
    code, added, out = triage("", [], fail=True)
    assert code == 1
    assert added == []
    assert "HTTP 403" in out
