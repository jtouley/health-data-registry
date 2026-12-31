"""scripts/alert_issue.sh: the one way a workflow opens its alert issue, or comments on the open one. Anyone can open
an issue with the same title, so only one the workflows opened counts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "alert_issue.sh"


def _run(tmp_path: Path, found: str, *args: str) -> list[list[str]]:
    """Run the script with a stand-in gh that answers the lookup with ``found``; return each call's arguments."""
    log = tmp_path / "calls"
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/bash\nprintf \'%s\\0\' "$@" >> "$CALLS"; printf \'\\n\\0\' >> "$CALLS"\n'
        '[ "$1" = api ] && printf \'%s\' "$FOUND"\nexit 0\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "CALLS": str(log),
        "FOUND": found,
        "GITHUB_REPOSITORY": "o/r",
        "TITLE": 'main is "red"',
        "LABELS": "type: ci,area: ci",
    }
    subprocess.run(["/bin/bash", str(SCRIPT), *args], env=env, check=True, capture_output=True)  # noqa: S603
    return [c.split("\0")[:-1] for c in log.read_text(encoding="utf-8").split("\n\0") if c]


def test_the_lookup_takes_only_an_issue_the_workflows_opened(tmp_path: Path) -> None:
    lookup = _run(tmp_path, "", "body")[0]
    assert lookup[:2] == ["api", "--paginate"]  # the REST list: the search index lags
    assert lookup[2] == "repos/o/r/issues?state=open&creator=github-actions%5Bbot%5D&per_page=100"
    assert "select(.title == env.TITLE and .pull_request == null)" in lookup[lookup.index("--jq") + 1]


@pytest.mark.parametrize(("args", "said"), [(("body", "again"), "again"), (("body",), "body")])
def test_an_open_issue_gets_a_comment(tmp_path: Path, args: tuple[str, ...], said: str) -> None:
    _, call = _run(tmp_path, "7", *args)
    assert call == ["issue", "comment", "7", "--repo", "o/r", "--body", said]


def test_no_open_issue_opens_one_with_its_labels(tmp_path: Path) -> None:
    _, call = _run(tmp_path, "", "body", "again")
    assert call == [
        "issue", "create", "--repo", "o/r", "--title", 'main is "red"', "--body", "body",
        "--label", "type: ci,area: ci",
    ]  # fmt: skip


def test_no_workflow_finds_an_issue_by_title_alone() -> None:
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for call in text.split("gh issue list")[1:]:
            assert "--author" in call.split("\n")[0], path.name
