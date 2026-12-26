"""Write every file generated from the workflows in src/health_data_registry/helpers.py.

`make docs` (no arguments) writes the files kept in git: docs/helpers.md, the template's Claude Code skills
(template/.claude/skills/<name>/SKILL.md), the plugin (plugin/), its marketplace (.claude-plugin/marketplace.json),
the tool lists in README.md, docs/tools.md and CLAUDE.md, the version and date in CITATION.cff, and the site pages
(site/) with the README blocks they share (webpages.py).
Skill folders that no longer match a workflow are removed.
`--check` writes nothing and fails, listing each file, if any of those files differs from what `make docs` would
write (the pre-commit hook `generated-current`, through `scripts/commit_checks.py generated`, which CI's Checks
job runs too).

`make kit` (--kit DIR) builds the Claude Projects kit into DIR (default dist/projects-kit, ignored by git): the
Project instructions, the knowledge files and one upload zip per skill. DIR is emptied first.
"""

import argparse
import shutil
import sys
from pathlib import Path

from health_data_registry import distribution, webpages
from health_data_registry.helpers import SKILLS, SKILLS_DIR, generated_files

root = Path(__file__).resolve().parents[1]


def prune(skills_dir: Path) -> None:
    keep = {w.name for w in SKILLS}
    if skills_dir.is_dir():
        for d in skills_dir.iterdir():
            if d.is_dir() and d.name not in keep:
                shutil.rmtree(d)
                print(f"removed {d.relative_to(root)}")


def whole_files() -> dict[str, str]:
    """Every file written whole: the helpers, the skills, the plugin, CITATION.cff and the two site pages."""
    cited = {distribution.CITATION_PATH: distribution.citation_file(root)}
    return {**generated_files(), **distribution.plugin_files(root), **cited, **webpages.pages(root)}


def write_docs() -> None:
    prune(root / SKILLS_DIR)
    prune(root / distribution.PLUGIN_DIR / "skills")
    for rel, text in whole_files().items():
        out = root / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"wrote {rel}")
    for rel, new in tool_lists().items():
        path = root / rel
        if new != path.read_text(encoding="utf-8"):
            path.write_text(new, encoding="utf-8")
            print(f"wrote the generated blocks in {rel}")


def tool_lists() -> dict[str, str]:
    """Each file that carries the generated tool list or install steps, as `make docs` would leave it."""
    table = distribution.tool_table()
    steps = distribution.install_steps(distribution.settings(root))
    out: dict[str, str] = {}
    for rel in dict.fromkeys((*distribution.TOOL_LIST_FILES, *distribution.INSTALL_FILES)):
        text = distribution.with_tool_table((root / rel).read_text(encoding="utf-8"), table)
        text = distribution.with_block(text, distribution.INSTALL_START, distribution.INSTALL_END, steps)
        out[rel] = webpages.readme_blocks(root, text) if rel == "README.md" else text
    return out


def stale_skill_dirs() -> list[Path]:
    keep = {w.name for w in SKILLS}
    found: list[Path] = []
    for skills_dir in (root / SKILLS_DIR, root / distribution.PLUGIN_DIR / "skills"):
        if skills_dir.is_dir():
            found += sorted(d for d in skills_dir.iterdir() if d.is_dir() and d.name not in keep)
    return found


def docs_drift() -> list[str]:
    """What `make docs` would change, one line per file; empty when every generated file is current."""
    out = [f"{d.relative_to(root)}/ matches no workflow, so make docs removes it" for d in stale_skill_dirs()]
    expected = {**whole_files(), **tool_lists()}
    for rel, text in expected.items():
        path = root / rel
        if not path.is_file():
            out.append(f"{rel} is missing")
        elif path.read_text(encoding="utf-8") != text:
            out.append(f"{rel} differs")
    return out


def check_docs() -> int:
    drift = docs_drift()
    if not drift:
        return 0
    print("Generated files are out of date (make docs would change them):", file=sys.stderr)
    for line in drift:
        print(f"  {line}", file=sys.stderr)
    print("Run `make docs`, then stage what it wrote.", file=sys.stderr)
    return 1


def write_kit(out: Path) -> None:
    if out.exists():
        shutil.rmtree(out)
    for rel, data in distribution.kit_files(root).items():
        path = out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(f"wrote {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kit", metavar="DIR", type=Path, help="build the Claude Projects kit into DIR")
    parser.add_argument(
        "--check", action="store_true", help="fail if make docs would change a file; write nothing"
    )
    args = parser.parse_args()
    if args.check:
        sys.exit(check_docs())
    if args.kit:
        write_kit(args.kit if args.kit.is_absolute() else root / args.kit)
    else:
        write_docs()
