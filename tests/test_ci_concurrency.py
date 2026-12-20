"""Concurrency of the CI and CodeQL workflows: a pull request's newer push cancels its older run; CI gives every push
to main a group of its own, so every merged commit gets its own run; CodeQL's pushes to main share one group, so a
newer push replaces a run still waiting to start but never cancels a running one; merge-queue, nightly and manual
runs each keep a group of their own. The routing check keeps a run per push to main, since it
compares each push's tip with the one before it; tests/test_routing_workflow.py::test_every_main_commit_gets_a_run_of_its_own
pins that."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _concurrency(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return data["concurrency"]


_TOKEN = re.compile(r"\s*(\|\||&&|==|\(|\)|'[^']*'|github\.\w+)")


def _evaluate(expr: str, ctx: dict[str, str]) -> str:
    """A GitHub expression of the shapes these workflows use (`==`, `&&`, `||`, parentheses, string literals and
    github.* values), with GitHub's short-circuit values: `a && b || c` is b when a is truthy, else c. Like GitHub, `==`
    ignores case and booleans render as `true`/`false`. Only these shapes: not a full GitHub evaluator."""
    tokens: list[str] = []
    pos, text = 0, expr.strip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        assert m, f"unexpected text in {expr!r} at {pos}"
        tokens.append(m[1])
        pos = m.end()
    tokens.append("")

    def atom(i: int) -> tuple[Any, int]:
        tok = tokens[i]
        if tok == "(":
            val, i = either(i + 1)
            assert tokens[i] == ")"
            return val, i + 1
        if tok.startswith("'"):
            return tok[1:-1], i + 1
        assert tok.startswith("github."), tok
        return ctx[tok.removeprefix("github.")], i + 1

    def equal(i: int) -> tuple[Any, int]:
        left, i = atom(i)
        while tokens[i] == "==":
            right, i = atom(i + 1)
            left = str(left).lower() == str(right).lower()
        return left, i

    def both(i: int) -> tuple[Any, int]:
        left, i = equal(i)
        while tokens[i] == "&&":
            right, i = equal(i + 1)
            left = right if left else left
        return left, i

    def either(i: int) -> tuple[Any, int]:
        left, i = both(i)
        while tokens[i] == "||":
            right, i = both(i + 1)
            left = left if left else right
        return left, i

    val, i = either(0)
    assert tokens[i] == "", f"trailing tokens in {expr!r}"
    return str(val).lower() if isinstance(val, bool) else str(val)


def _resolve(text: str, ctx: dict[str, str]) -> str:
    return re.sub(r"\$\{\{(.*?)\}\}", lambda m: _evaluate(m[1], ctx), text)


EVENTS = {
    "pr 1": {"event_name": "pull_request", "ref": "refs/pull/1/merge", "sha": "a" * 40},
    "pr 1 again": {"event_name": "pull_request", "ref": "refs/pull/1/merge", "sha": "b" * 40},
    "main": {"event_name": "push", "ref": "refs/heads/main", "sha": "c" * 40},
    "main again": {"event_name": "push", "ref": "refs/heads/main", "sha": "d" * 40},
    "queue": {"event_name": "merge_group", "ref": "refs/heads/gh-readonly-queue/main/x", "sha": "e" * 40},
    "queue again": {
        "event_name": "merge_group",
        "ref": "refs/heads/gh-readonly-queue/main/y",
        "sha": "f" * 40,
    },
    "nightly": {"event_name": "schedule", "ref": "refs/heads/main", "sha": "c" * 40},
    "nightly again": {"event_name": "schedule", "ref": "refs/heads/main", "sha": "d" * 40},
    "by hand": {"event_name": "workflow_dispatch", "ref": "refs/heads/main", "sha": "d" * 40},
}


@pytest.mark.parametrize("workflow", ["ci.yml", "codeql.yml", "codeql-actions.yml"])
def test_main_pushes_share_a_group_and_nothing_running_is_cancelled(workflow: str) -> None:
    conc = _concurrency(workflow)
    group = {k: _resolve(conc["group"], ctx) for k, ctx in EVENTS.items()}
    cancel = {k: _resolve(str(conc["cancel-in-progress"]), ctx) for k, ctx in EVENTS.items()}
    assert group["pr 1"] == group["pr 1 again"] and cancel["pr 1"] == "true"
    assert cancel["main"] == "false"
    if workflow == "ci.yml":
        # A group per commit: every merged commit gets its own full run, never replaced by a later push (the
        # maintainer's decision of 13 Dec 2026).
        assert group["main"] != group["main again"]
        # Keyed by the commit itself, so a re-run of a commit's run joins only that commit's group.
        assert group["main"].endswith(EVENTS["main"]["sha"]) and group["main again"].endswith(
            EVENTS["main again"]["sha"]
        )
    else:
        # One group for pushes to main: GitHub keeps the running run and one pending run, so a newer push replaces
        # only a run still waiting to start.
        assert group["main"] == group["main again"]
    for other in ("queue", "nightly", "by hand"):
        assert cancel[other] == "false"
        assert group[other] not in (group["main"], group["pr 1"])
    # Each merge-queue entry and each nightly run is never replaced by a later one.
    assert group["queue"] != group["queue again"]
    assert group["nightly"] != group["nightly again"]
    assert len({group[k] for k in ("pr 1", "main", "queue", "nightly", "by hand")}) == 5
