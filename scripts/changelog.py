"""Changelog fragments: one file per change in changelog.d/, assembled into CHANGELOG.md when a version is cut.

  python scripts/changelog.py check               # every fragment parses; CHANGELOG.md's [Unreleased] holds no entry
  python scripts/changelog.py preview             # what [Unreleased] holds now, assembled from the fragments
  python scripts/changelog.py release X.Y.Z [--date YYYY-MM-DD]
                                                  # write "## [X.Y.Z] - date" from the fragments, delete them
  python scripts/changelog.py notes X.Y.Z         # print the "## [X.Y.Z]" section's notes (release.yml)

Why: every pull request used to add its line under [Unreleased] in CHANGELOG.md, at the same spot, so nearly every
open pull request conflicted with main there. GitHub's own merge ignores a `merge=union` attribute (tried on
11 Dec 2026, #659 and #660), so each change now writes its own file, and no two pull requests touch the same one.

A fragment is changelog.d/<name>.md, <name> lowercase letters, digits and hyphens. It holds one or more sections,
each a `### <Section>` line (Security, Added, Changed, Deprecated, Removed or Fixed, as in Keep a Changelog) followed
by its entries: each entry starts with "- " and may continue on lines indented by two or more spaces, also after a
blank line (a second paragraph); blank lines are allowed between entries. Nothing else: no other heading, no text
outside an entry. changelog.d/README.md explains the folder and is not a fragment; hidden files (.DS_Store) are
ignored; a symbolic link is refused.

`release` takes the fragments in file-name order, puts each section's entries together (sections in the order
above), writes the version's section right below [Unreleased] and its link definition below [Unreleased]'s, and
deletes the fragments it used. It refuses while a fragment is not tracked by git, so an uncommitted draft is never
released and deleted. release.yml then takes the GitHub release's notes from `notes`: that section's text, up to
the next "## " heading, less the footer's link definitions at its end, which are never part of a release's notes.
`notes` uses the standard library only, so release.yml runs it with no install.

`check` runs as a pre-commit hook and so in CI's Checks job (pre-commit run --all-files).
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import subprocess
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
DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
UNRELEASED = "## [Unreleased]"
# The footer's link for [Unreleased], whose repository URL the new version's link reuses.
UNRELEASED_LINK = re.compile(r"^\[Unreleased\]: (https://github\.com/[^/\s]+/[^/\s]+)/\S*$", re.MULTILINE)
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
    blanks = 0  # blank lines since the open entry's last line: kept only if an indented line continues it

    def close_entry() -> None:
        nonlocal entry, blanks
        if entry is not None:
            entries.append("\n".join(entry))
            entry = None
        blanks = 0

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
            if entry is not None:
                blanks += 1
        elif line.startswith("- "):
            if section is None:
                raise FragmentError(f"{where}:{n}: an entry before any '### <Section>' heading")
            close_entry()
            entry = [line.rstrip()]
        elif line.startswith("  ") and entry is not None:
            entry.extend([""] * blanks + [line.rstrip()])
            blanks = 0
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
        if path.name == README or path.name.startswith("."):
            continue  # hidden files are an editor's or Finder's (.DS_Store), never a fragment
        if path.is_symlink():
            raise FragmentError(
                f"{FRAGMENTS}/{path.name}: a symbolic link, not a fragment; write the file itself"
            )
        if not path.is_file() or not NAME.fullmatch(path.name):
            raise FragmentError(
                f"{FRAGMENTS}/{path.name}: not a fragment name; use lowercase letters, digits and hyphens, ending .md"
            )
        paths.append(path)
    return paths


def git(root: Path, *args: str) -> str:
    """git with fixed arguments in the checkout at root; its output. CalledProcessError when git fails."""
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True, text=True).stdout


def untracked(root: Path, paths: list[Path]) -> list[str]:
    """The fragments git does not track (not committed or staged); FragmentError outside a git checkout."""
    try:
        out = git(root, "ls-files", "-z", "--", FRAGMENTS)
    except (OSError, subprocess.CalledProcessError):
        raise FragmentError(
            f"{root}: not a git checkout, so the fragments to release cannot be told apart"
        ) from None
    tracked = {Path(name).name for name in out.split("\0") if name}
    return [f"{FRAGMENTS}/{p.name}" for p in paths if p.name not in tracked]


def read_changelog(root: Path) -> str:
    try:
        return (root / CHANGELOG).read_text(encoding="utf-8")
    except OSError as e:
        raise FragmentError(f"{CHANGELOG}: cannot be read ({e.strerror or e})") from None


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
        check_changelog(read_changelog(root))
    except FragmentError as e:
        problems.append(str(e))
    return problems


def release(root: Path, version: str, date: str) -> list[Path]:
    """Write the version's section from the fragments, below [Unreleased]; return the fragments to delete."""
    if not VERSION.fullmatch(version):
        raise FragmentError(f"'{version}' is not a version X.Y.Z")
    try:
        if not DATE.fullmatch(date):
            raise ValueError(date)
        dt.date.fromisoformat(date)
    except ValueError:
        raise FragmentError(f"'{date}' is not a date YYYY-MM-DD") from None
    path = root / CHANGELOG
    text = read_changelog(root)
    if re.search(rf"^## \[{re.escape(version)}\]", text, flags=re.MULTILINE):
        raise FragmentError(f"{CHANGELOG} already has a '## [{version}]' section")
    check_changelog(text)
    used = fragment_paths(root)
    notes = collect(root)
    if not notes.sections:
        raise FragmentError(f"no fragments in {FRAGMENTS}/, so there is nothing to release")
    if loose := untracked(root, used):
        raise FragmentError(
            "not tracked by git, so not released: " + ", ".join(loose) + "; commit them, or move them out of "
            f"{FRAGMENTS}/ first"
        )
    head, body, rest = split_changelog(text)
    section = f"## [{version}] - {date}\n\n{notes.render()}"
    # Keep a Changelog's footer: [Unreleased] compares this version with HEAD, and the version's own link definition
    # goes below it (newest first).
    if link := UNRELEASED_LINK.search(rest):
        footer = f"[Unreleased]: {link[1]}/compare/v{version}...HEAD\n[{version}]: {link[1]}/releases/tag/v{version}"
        rest = rest[: link.start()] + footer + rest[link.end() :]
    tail = "\n" + rest.lstrip("\n") if rest.strip() else ""
    path.write_text(head + body.rstrip("\n") + "\n\n" + section + tail, encoding="utf-8")
    return used


def notes(root: Path, version: str) -> str:
    """The "## [X.Y.Z]" section's text: from below its heading to the next "## " heading, less the link definitions
    and blank lines at its end (the footer, below the last section). A link definition with notes after it is part
    of the notes, so a reference link inside a section never cuts the rest of the section off."""
    if not VERSION.fullmatch(version):
        raise FragmentError(f"'{version}' is not a version X.Y.Z")
    lines = read_changelog(root).splitlines()
    heading = re.compile(rf"## \[{re.escape(version)}\]( .*)?")
    start = next((i for i, line in enumerate(lines) if heading.fullmatch(line.rstrip())), None)
    cut = (
        f"Cut it in the release pull request with make changelog VERSION={version} (changelog.d/README.md), "
        "and tag the commit that has it."
    )
    if start is None:
        raise FragmentError(f"{CHANGELOG} has no '## [{version}]' section. {cut}")
    body = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        body.append(line)
    while body and (not body[-1].strip() or LINK_DEF.fullmatch(body[-1].rstrip())):
        body.pop()
    if not any(line.startswith("- ") for line in body):
        raise FragmentError(f"{CHANGELOG}'s '## [{version}]' section has no notes (no '- ' entry). {cut}")
    return "\n".join(body).strip("\n") + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="every fragment parses; [Unreleased] in CHANGELOG.md holds no entry")
    sub.add_parser("preview", help="print [Unreleased] as the fragments make it")
    rel = sub.add_parser("release", help="write the version's section from the fragments and delete them")
    rel.add_argument("version")
    rel.add_argument("--date", default=dt.date.today().isoformat(), help="YYYY-MM-DD (default: today)")
    nts = sub.add_parser(
        "notes", help="print the version's section of CHANGELOG.md (the GitHub release's notes)"
    )
    nts.add_argument("version")
    a = ap.parse_args(argv)
    root: Path = a.root
    try:
        if a.command == "check":
            problems = check(root)
            for p in problems:
                print(p, file=sys.stderr)
            return 1 if problems else 0
        if a.command == "notes":
            print(notes(root, a.version), end="")
            return 0
        if a.command == "preview":
            print(f"{UNRELEASED}\n\n{collect(root).render()}", end="")
            return 0
        stuck = []
        for used in release(root, a.version, a.date):
            try:
                used.unlink()
            except OSError:
                stuck.append(f"{FRAGMENTS}/{used.name}")
        if stuck:
            print(
                f"{CHANGELOG}: wrote '## [{a.version}] - {a.date}', but could not delete "
                + ", ".join(stuck)
                + ". Delete them by hand before the next release, or they are released again.",
                file=sys.stderr,
            )
            return 1
        print(
            f"{CHANGELOG}: wrote '## [{a.version}] - {a.date}' and deleted its fragments from {FRAGMENTS}/."
        )
        return 0
    except FragmentError as e:
        print(e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
