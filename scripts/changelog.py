"""Changelog fragments: one file per change in changelog.d/, assembled into CHANGELOG.md when a version is cut.

  python scripts/changelog.py check               # every fragment parses; CHANGELOG.md's [Unreleased] holds no entry
  python scripts/changelog.py preview             # what [Unreleased] holds now, assembled from the fragments
  python scripts/changelog.py release X.Y.Z [--date YYYY-MM-DD]
                                                  # write "## [X.Y.Z] - date" from the fragments, delete them

Why: every pull request used to add its line under [Unreleased] in CHANGELOG.md, at the same spot, so nearly every
open pull request conflicted with main there. GitHub's own merge ignores a `merge=union` attribute (tried on
11 Dec 2026, #659 and #660), so each change now writes its own file, and no two pull requests touch the same one.

A fragment is changelog.d/<name>.md, <name> lowercase letters, digits and hyphens. It holds one or more sections,
each a `### <Section>` line (Security, Added, Changed, Deprecated, Removed or Fixed, as in Keep a Changelog) followed
by its entries: each entry starts with "- " and may continue on lines indented by two or more spaces; blank lines
are allowed between entries. Nothing else: no other heading, no text outside an entry. changelog.d/README.md
explains the folder and is not a fragment.

`release` takes the fragments in file-name order, puts each section's entries together (sections in the order
above), writes the version's section right below [Unreleased], and deletes the fragments it used. release.yml then
reads that "## [X.Y.Z]" section for the GitHub release's notes, as before. `check` runs as a pre-commit hook and so
in CI's Checks job (pre-commit run --all-files).
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHANGELOG = "CHANGELOG.md"
FRAGMENTS = "changelog.d"
README = "README.md"
SECTIONS = ("Security", "Added", "Changed", "Deprecated", "Removed", "Fixed")
NAME = re.compile(r"[a-z0-9][a-z0-9-]*\.md")
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
UNRELEASED = "## [Unreleased]"
LINK_DEF = re.compile(r"\[[^\]]+\]: \S+")
# All CHANGELOG.md's [Unreleased] section holds: a pointer to the fragments.
POINTER = (
    "Changes not yet in a release are in [changelog.d/](changelog.d/README.md), one file per change; "
    "`make changelog-preview` shows them together."
)


class FragmentError(ValueError):
    """A fragment or CHANGELOG.md that does not follow the format; the message names the file and line."""


@dataclass
class Notes:
    """Entries by section, each entry its lines as written (continuation lines kept)."""

    sections: dict[str, list[str]] = field(default_factory=dict)

    def add(self, other: Notes) -> None:
        for name, entries in other.sections.items():
            self.sections.setdefault(name, []).extend(entries)

    def render(self) -> str:
        parts = []
        for name in SECTIONS:
            entries = self.sections.get(name)
            if entries:
                parts.append(f"### {name}\n\n" + "\n".join(entries) + "\n")
        return "\n".join(parts)


def parse(text: str, where: str) -> Notes:
    """A fragment's sections and entries; FragmentError names the first line that breaks the format."""
    notes = Notes()
    section: str | None = None
    entry: list[str] | None = None
    entries: list[str] = []

    def close_entry() -> None:
        nonlocal entry
        if entry is not None:
            entries.append("\n".join(entry))
            entry = None

    def close_section(line_no: int) -> None:
        close_entry()
        if section is not None:
            if not entries:
                raise FragmentError(f"{where}:{line_no}: section '### {section}' has no entry")
            notes.sections.setdefault(section, []).extend(entries)

    for n, line in enumerate(text.splitlines(), start=1):
        if line.startswith("#"):
            m = re.fullmatch(r"### (\S.*?)\s*", line)
            if not m or m[1] not in SECTIONS:
                raise FragmentError(
                    f"{where}:{n}: '{line}' is not a section heading; use one of "
                    + ", ".join(f"'### {s}'" for s in SECTIONS)
                )
            close_section(n)
            section, entries = m[1], []
        elif not line.strip():
            close_entry()
        elif line.startswith("- "):
            if section is None:
                raise FragmentError(f"{where}:{n}: an entry before any '### <Section>' heading")
            close_entry()
            entry = [line.rstrip()]
        elif line.startswith("  ") and entry is not None:
            entry.append(line.rstrip())
        else:
            raise FragmentError(
                f"{where}:{n}: text outside an entry; start an entry with '- ' and indent its further lines"
            )
    close_section(len(text.splitlines()) + 1)
    if not notes.sections:
        raise FragmentError(f"{where}: no entry; a fragment holds at least one '### <Section>' with an entry")
    return notes


def fragment_paths(root: Path) -> list[Path]:
    """The fragments, in file-name order; FragmentError for a file in changelog.d/ that cannot be one."""
    folder = root / FRAGMENTS
    if not folder.is_dir():
        return []
    paths = []
    for path in sorted(folder.iterdir()):
        if path.name == README:
            continue
        if not path.is_file() or not NAME.fullmatch(path.name):
            raise FragmentError(
                f"{FRAGMENTS}/{path.name}: not a fragment name; use lowercase letters, digits and hyphens, ending .md"
            )
        paths.append(path)
    return paths


def collect(root: Path) -> Notes:
    notes = Notes()
    for path in fragment_paths(root):
        notes.add(parse(path.read_text(encoding="utf-8"), f"{FRAGMENTS}/{path.name}"))
    return notes


def split_changelog(text: str) -> tuple[str, str, str]:
    """(everything up to and including the [Unreleased] heading line, its body, the rest from the next '## ')."""
    lines = text.splitlines(keepends=True)
    try:
        start = next(i for i, line in enumerate(lines) if line.rstrip("\n") == UNRELEASED)
    except StopIteration:
        raise FragmentError(f"{CHANGELOG}: no '{UNRELEASED}' heading") from None
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    # Link definitions at the very end ("[Unreleased]: <url>") are the file's footer, not the section's body.
    while end > start + 1 and (not lines[end - 1].strip() or LINK_DEF.fullmatch(lines[end - 1].rstrip("\n"))):
        end -= 1
    return "".join(lines[: start + 1]), "".join(lines[start + 1 : end]), "".join(lines[end:])


def check_changelog(text: str) -> None:
    """[Unreleased] holds the pointer and nothing else: an entry there belongs in a fragment."""
    _, body, _ = split_changelog(text)
    if body.strip() != POINTER:
        raise FragmentError(
            f"{CHANGELOG}: [Unreleased] holds more than its pointer to {FRAGMENTS}/. Put the entry in a file of its "
            f"own, {FRAGMENTS}/<short-name>.md (format: {FRAGMENTS}/{README}), and leave [Unreleased] as:\n\n{POINTER}"
        )


def check(root: Path) -> list[str]:
    problems = []
    try:
        collect(root)
    except FragmentError as e:
        problems.append(str(e))
    try:
        check_changelog((root / CHANGELOG).read_text(encoding="utf-8"))
    except FragmentError as e:
        problems.append(str(e))
    return problems


def release(root: Path, version: str, date: str) -> list[Path]:
    """Write the version's section from the fragments, below [Unreleased]; return the fragments to delete."""
    if not VERSION.fullmatch(version):
        raise FragmentError(f"'{version}' is not a version X.Y.Z")
    dt.date.fromisoformat(date)
    path = root / CHANGELOG
    text = path.read_text(encoding="utf-8")
    if re.search(rf"^## \[{re.escape(version)}\]", text, flags=re.MULTILINE):
        raise FragmentError(f"{CHANGELOG} already has a '## [{version}]' section")
    check_changelog(text)
    used = fragment_paths(root)
    notes = collect(root)
    if not notes.sections:
        raise FragmentError(f"no fragments in {FRAGMENTS}/, so there is nothing to release")
    head, body, rest = split_changelog(text)
    section = f"## [{version}] - {date}\n\n{notes.render()}"
    tail = "\n" + rest.lstrip("\n") if rest.strip() else ""
    path.write_text(head + body.rstrip("\n") + "\n\n" + section + tail, encoding="utf-8")
    return used


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="every fragment parses; [Unreleased] in CHANGELOG.md holds no entry")
    sub.add_parser("preview", help="print [Unreleased] as the fragments make it")
    rel = sub.add_parser("release", help="write the version's section from the fragments and delete them")
    rel.add_argument("version")
    rel.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD (default: today)")
    a = ap.parse_args(argv)
    root: Path = a.root
    try:
        if a.command == "check":
            problems = check(root)
            for p in problems:
                print(p, file=sys.stderr)
            return 1 if problems else 0
        if a.command == "preview":
            print(f"{UNRELEASED}\n\n{collect(root).render()}", end="")
            return 0
        for used in release(root, a.version, a.date):
            used.unlink()
        print(
            f"{CHANGELOG}: wrote '## [{a.version}] - {a.date}' and deleted its fragments from {FRAGMENTS}/."
        )
        return 0
    except FragmentError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
