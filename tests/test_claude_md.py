"""CLAUDE.md gives each hard rule in short; `.claude/rules/` holds each one's full text; the files it names exist."""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
RULE = re.compile(r"^(\d+)\. \*\*", re.M)
# A relative link, a backticked path or file name, or an @import.
NAMED = re.compile(
    r"\]\((?!https?:|#)([^)#\s]+)"
    r"|`((?:[\w.-]+/)+(?:[\w.-]+\.\w+)?|[\w.-]+\.(?:md|py|ya?ml|toml))`"
    r"|^@(\S+)",
    re.M,
)
# A branch prefix, and the sealed sets, which are there only when there are any.
NOT_FILES = {"wip/", "eval/sealed/"}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_each_hard_rule_is_once_in_claude_md_and_once_under_rules() -> None:
    short = read(ROOT / "CLAUDE.md").split("\n## Hard rules\n")[1].split("\n## ")[0]
    full = "\n".join(read(p) for p in sorted((ROOT / ".claude/rules").glob("*.md")))
    numbers = list(range(1, 19))
    assert [int(n) for n in RULE.findall(short)] == numbers
    assert sorted(int(n) for n in RULE.findall(full)) == numbers


def test_every_file_claude_md_names_exists() -> None:
    names = {next(g for g in found if g) for found in NAMED.findall(read(ROOT / "CLAUDE.md"))}
    # A bare file name is one at the root, in the package or a workflow.
    homes = (ROOT, ROOT / "src/health_data_registry", ROOT / ".github/workflows")
    missing = sorted(n for n in names - NOT_FILES if not any((home / n).exists() for home in homes))
    assert not missing


def test_every_rules_file_loads_for_all_code() -> None:
    """A hard rule's full text loads for every file under src/ and scripts/, so a new module can't be missed."""
    code = [
        PurePosixPath(p.relative_to(ROOT).as_posix())
        for top in ("src", "scripts")
        for p in (ROOT / top).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    ]
    assert code
    missed = {}
    for rules in sorted((ROOT / ".claude/rules").glob("*.md")):
        text = read(rules)
        if not RULE.search(text):  # tests.md holds no hard rule
            continue
        patterns = re.findall(r'^  - "(.+)"$', text.split("\n---\n")[0], re.M)
        left = [str(f) for f in code if not any(f.full_match(pattern) for pattern in patterns)]
        if left:
            missed[rules.name] = left[:5]
    assert not missed
