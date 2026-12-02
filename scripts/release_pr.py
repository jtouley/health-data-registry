"""The release pull request (.github/workflows/release-pr.yml): the next version, its files and its CHANGELOG entry.

Usage:
  python scripts/release_pr.py plan [--config FILE]
  python scripts/release_pr.py apply [--config FILE] [--date YYYY-MM-DD]
  python scripts/release_pr.py body [--config FILE] [--mutation FILE]
  python scripts/release_pr.py tag-needed [--config FILE] [--github-output FILE]
  python scripts/release_pr.py meta --version X.Y.Z [--config FILE] [--github-output FILE]

Everything the script decides comes from config/release.yaml: which commit types move the version and how, the
CHANGELOG sections, the branch, title and commit message, and every file that carries the version (each a pattern
and how often it must match). Nothing about the project is written here.

plan        the commits on HEAD since the newest vX.Y.Z tag that is an ancestor of it (all of history before the
            first), the bump they call for (the largest; a breaking change by `!` or a "BREAKING CHANGE:" footer),
            and the next version, as JSON. "next" is null when nothing merged calls for a release.
apply       writes the next version into every configured file and moves CHANGELOG.md's [Unreleased] notes into a
            new "## [X.Y.Z] - date" section, followed by the merged commits grouped by section. A file whose
            matches differ in number or value from the config and the current version stops the script before
            anything is written. Run on a fresh checkout of main: the workflow commits the result.
body        the pull request's description: the version, why, what merged, and the mutation status as a warning
            (scripts/mutation_nightly.py gate --advisory output, if given): mutation blocks nothing (hard rule 13).
tag-needed  on main after a merge: the version HEAD carries when HEAD changed it and no vX.Y.Z tag names it yet,
            written as `version=X.Y.Z` (empty when no tag is due). The workflow then creates the tag on HEAD.
meta        the branch, pull request title and commit message for a version, as key=value lines.

The workflow runs this on main only; it pushes the branch and opens or updates the pull request through the API.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = ROOT / "config" / "release.yaml"
CHANGELOG = "CHANGELOG.md"
UNRELEASED = "## [Unreleased]"
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
TAG_GLOB = "v[0-9]*.[0-9]*.[0-9]*"
SUBJECT = re.compile(r"^(?P<type>[A-Za-z][\w ,/-]*?)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s+(?P<desc>.+)$")
BREAKING_FOOTER = re.compile(r"(?m)^BREAKING[ -]CHANGE:\s")
BUMPS = ("none", "patch", "minor", "major")
SEP = "\x1f"
END = "\x1e"


class ReleaseConfigError(ValueError):
    """config/release.yaml or a versioned file is not what the script can work with; nothing was written."""


# config ------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class VersionFile:
    path: str
    pattern: re.Pattern[str]
    count: int


@dataclass(frozen=True)
class TypeRule:
    bump: str
    section: str | None


@dataclass(frozen=True)
class Config:
    branch: str
    title: str
    commit_message: str
    source: str
    files: tuple[VersionFile, ...]
    types: dict[str, TypeRule]
    default: TypeRule
    breaking: str
    breaking_before_1: str
    sections: tuple[str, ...]

    def rule(self, kind: str) -> TypeRule:
        return self.types.get(kind.lower(), self.default)


def _rule(raw: Any, where: str) -> TypeRule:
    if not isinstance(raw, dict) or set(raw) != {"bump", "section"}:
        raise ReleaseConfigError(f"{where}: needs exactly bump and section")
    if raw["bump"] not in BUMPS:
        raise ReleaseConfigError(f"{where}: bump must be one of {', '.join(BUMPS)}")
    if raw["section"] is not None and not isinstance(raw["section"], str):
        raise ReleaseConfigError(f"{where}: section is a heading or null")
    if raw["bump"] != "none" and raw["section"] is None:
        raise ReleaseConfigError(f"{where}: a type that releases needs a section")
    return TypeRule(raw["bump"], raw["section"])


def load_config(path: Path = DEFAULT_CONFIG) -> Config:
    """Strict: every key known, every pattern compiles and has a `version` group, every section listed."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as e:
        raise ReleaseConfigError(f"{path} can't be read: {e}") from e
    keys = {"branch", "title", "commit_message", "version", "types", "default", "breaking", "sections"}
    if not isinstance(raw, dict) or set(raw) != keys:
        raise ReleaseConfigError(f"{path}: needs exactly {', '.join(sorted(keys))}")
    for k in ("branch", "title", "commit_message"):
        if not isinstance(raw[k], str) or not raw[k].strip():
            raise ReleaseConfigError(f"{path}: {k} must be text")
    if not re.fullmatch(r"[A-Za-z0-9._/-]+", raw["branch"]) or raw["branch"] == "main":
        raise ReleaseConfigError(f"{path}: branch must be a plain branch name other than main")
    for k in ("title", "commit_message"):
        if "{version}" not in raw[k]:
            raise ReleaseConfigError(f"{path}: {k} must contain {{version}}")
    version = raw["version"]
    if not isinstance(version, dict) or set(version) != {"source", "files"}:
        raise ReleaseConfigError(f"{path}: version needs exactly source and files")
    files = []
    for i, f in enumerate(version["files"] or []):
        where = f"{path}: version.files[{i}]"
        if not isinstance(f, dict) or set(f) != {"path", "pattern", "count"}:
            raise ReleaseConfigError(f"{where}: needs exactly path, pattern and count")
        try:
            pat = re.compile(f["pattern"])
        except re.error as e:
            raise ReleaseConfigError(f"{where}: the pattern doesn't compile ({e})") from e
        if "version" not in pat.groupindex:
            raise ReleaseConfigError(f"{where}: the pattern needs a group named version")
        if not isinstance(f["count"], int) or f["count"] < 1:
            raise ReleaseConfigError(f"{where}: count is a whole number of at least 1")
        if Path(f["path"]).is_absolute() or ".." in Path(f["path"]).parts:
            raise ReleaseConfigError(f"{where}: path is relative to the repository, inside it")
        files.append(VersionFile(f["path"], pat, f["count"]))
    if version["source"] not in {f.path for f in files}:
        raise ReleaseConfigError(f"{path}: version.source must be one of version.files")
    if not isinstance(raw["types"], dict) or not raw["types"]:
        raise ReleaseConfigError(f"{path}: types maps each commit type to its bump and section")
    types = {str(k).lower(): _rule(v, f"{path}: types.{k}") for k, v in raw["types"].items()}
    default = _rule(raw["default"], f"{path}: default")
    br = raw["breaking"]
    if not isinstance(br, dict) or set(br) != {"bump", "before_1"} or not set(br.values()) <= set(BUMPS):
        raise ReleaseConfigError(f"{path}: breaking needs bump and before_1, each one of {', '.join(BUMPS)}")
    sections = tuple(raw["sections"] or [])
    used = {r.section for r in [*types.values(), default] if r.section}
    if missing := used - set(sections):
        raise ReleaseConfigError(f"{path}: sections must list {', '.join(sorted(missing))}")
    return Config(
        branch=raw["branch"],
        title=raw["title"],
        commit_message=raw["commit_message"],
        source=version["source"],
        files=tuple(files),
        types=types,
        default=default,
        breaking=br["bump"],
        breaking_before_1=br["before_1"],
        sections=sections,
    )


# versions ----------------------------------------------------------------------------------------------------------


def parse_version(text: str) -> tuple[int, int, int]:
    m = SEMVER.fullmatch(text)
    if not m:
        raise ReleaseConfigError(f"{text!r} is not a version X.Y.Z")
    return int(m[1]), int(m[2]), int(m[3])


def bumped(current: str, bump: str) -> str | None:
    major, minor, patch = parse_version(current)
    if bump == "major":
        return f"{major + 1}.0.0"
    if bump == "minor":
        return f"{major}.{minor + 1}.0"
    if bump == "patch":
        return f"{major}.{minor}.{patch + 1}"
    return None


def read_version(cfg: Config, root: Path) -> str:
    found = _versions_in(cfg, (root / cfg.source).read_text(encoding="utf-8"))
    if len(found) != 1:
        raise ReleaseConfigError(f"{cfg.source}: the version pattern matched {len(found)} times, not once")
    parse_version(found[0])
    return found[0]


# commits -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    sha: str
    subject: str
    kind: str
    breaking: bool
    bump: str
    section: str | None


@dataclass
class Plan:
    current: str
    base: str | None
    bump: str
    next: str | None
    entries: list[Entry] = field(default_factory=list)
    # The current version was released by a merge whose tag CI hasn't let the tag job make yet: nothing to propose.
    pending_tag: bool = False


def classify(sha: str, subject: str, body: str, cfg: Config, current: str) -> Entry:
    m = SUBJECT.match(subject.strip())
    kind = m["type"].split(",")[0].strip().split(" ")[0] if m else ""
    rule = cfg.rule(kind) if m else cfg.default
    breaking = bool(m and m["bang"]) or bool(BREAKING_FOOTER.search(body))
    bump = rule.bump
    if breaking:
        bump = cfg.breaking_before_1 if parse_version(current)[0] == 0 else cfg.breaking
    section = rule.section or (cfg.default.section if breaking else None)
    return Entry(sha, subject.strip(), kind.lower(), breaking, bump, section if bump != "none" else None)


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout


def last_tag(root: Path) -> str | None:
    try:
        tag = _git(root, "describe", "--tags", "--abbrev=0", "--match", TAG_GLOB, "HEAD").strip()
    except subprocess.CalledProcessError:
        return None
    return tag if SEMVER.fullmatch(tag.removeprefix("v")) else None


def commits(root: Path, base: str | None) -> list[tuple[str, str, str]]:
    """(sha, subject, body) on HEAD since `base`, oldest first, first parent only (main's own merges)."""
    rng = [f"{base}..HEAD"] if base else ["HEAD"]
    out = _git(root, "log", "--first-parent", "--reverse", f"--format=%H{SEP}%s{SEP}%b{END}", *rng)
    rows = []
    for chunk in out.split(END):
        if chunk.strip():
            sha, subject, body = chunk.strip("\n").split(SEP, 2)
            rows.append((sha, subject, body))
    return rows


def _versions_in(cfg: Config, text: str) -> list[str]:
    vf = next(f for f in cfg.files if f.path == cfg.source)
    return [m["version"] for m in vf.pattern.finditer(text)]


def _version_at(cfg: Config, root: Path, rev: str) -> list[str]:
    try:
        return _versions_in(cfg, _git(root, "show", f"{rev}:{cfg.source}"))
    except subprocess.CalledProcessError:
        return []


def released_untagged(cfg: Config, root: Path, current: str) -> bool:
    """A commit on main moved the version from an earlier one to `current`, and no tag v<current> exists yet: a
    release PR merged and its tag is still to come. The version the project started with is not such a move."""
    if _git(root, "tag", "--list", f"v{current}").strip():
        return False
    for sha in _git(root, "log", "--first-parent", "--format=%H", "--", cfg.source).split():
        if _version_at(cfg, root, sha) != [current]:
            return False
        before = _version_at(cfg, root, f"{sha}^")
        if before and before != [current]:
            return True
    return False


def plan(cfg: Config, root: Path) -> Plan:
    current = read_version(cfg, root)
    base = last_tag(root)
    if released_untagged(cfg, root, current):
        return Plan(current, base, "none", None, pending_tag=True)
    entries = [classify(s, subj, body, cfg, current) for s, subj, body in commits(root, base)]
    bump = max((e.bump for e in entries), key=BUMPS.index, default="none")
    return Plan(current, base, bump, bumped(current, bump), entries)


# apply -------------------------------------------------------------------------------------------------------------


def set_versions(cfg: Config, root: Path, current: str, new: str) -> list[str]:
    """Every configured file with `new` in place of `current`; checks every file before writing any."""
    texts: dict[str, str] = {}
    for vf in cfg.files:
        text = texts.get(vf.path) or (root / vf.path).read_text(encoding="utf-8")
        found = list(vf.pattern.finditer(text))
        if len(found) != vf.count or any(m["version"] != current for m in found):
            got = ", ".join(m["version"] for m in found) or "none"
            raise ReleaseConfigError(
                f"{vf.path}: expected {vf.count} version(s) {current}, found {got}; nothing was written"
            )
        for m in reversed(found):
            text = text[: m.start("version")] + new + text[m.end("version") :]
        texts[vf.path] = text
    for p, text in texts.items():
        (root / p).write_text(text, encoding="utf-8")
    return sorted(texts)


def changelog_section(cfg: Config, p: Plan, date: str, notes: str) -> str:
    lines = [f"## [{p.next}] - {date}", ""]
    if notes.strip():
        lines += [notes.strip(), ""]
    grouped: dict[str, list[Entry]] = {}
    for e in p.entries:
        if e.section:
            grouped.setdefault(e.section, []).append(e)
    lines += ["### Merged since " + (p.base or "the start"), ""]
    for section in cfg.sections:
        if section in grouped:
            lines += [f"#### {section}", ""]
            lines += [f"- {e.subject}" + (" (breaking)" if e.breaking else "") for e in grouped[section]]
            lines.append("")
    return "\n".join(lines)


def update_changelog(cfg: Config, root: Path, p: Plan, date: str) -> None:
    path = root / CHANGELOG
    text = path.read_text(encoding="utf-8")
    if UNRELEASED not in text:
        raise ReleaseConfigError(f"{CHANGELOG} has no '{UNRELEASED}' heading; nothing was written")
    head, rest = text.split(UNRELEASED, 1)
    nxt = re.search(r"(?m)^## \[", rest)
    notes, tail = (rest[: nxt.start()], rest[nxt.start() :]) if nxt else (rest, "")
    section = changelog_section(cfg, p, date, notes)
    path.write_text(head + UNRELEASED + "\n\n" + section + ("\n" + tail if tail else ""), encoding="utf-8")


def apply(cfg: Config, root: Path, date: str) -> Plan:
    p = plan(cfg, root)
    if p.next is None:
        return p
    set_versions(cfg, root, p.current, p.next)
    update_changelog(cfg, root, p, date)
    return p


# body and tag ------------------------------------------------------------------------------------------------------


def body(cfg: Config, p: Plan, mutation: str = "") -> str:
    if p.pending_tag:
        return f"v{p.current} has merged; its tag is made once CI passes on main."
    if p.next is None:
        return "Nothing merged since the last release calls for a new version."
    why = [e for e in p.entries if e.bump == p.bump]
    lines = [
        f"Release **v{p.next}** (from {p.current}, a {p.bump} bump; config/release.yaml).",
        "",
        "This pull request is rebuilt from main after every merge (`.github/workflows/release-pr.yml`). Merging it "
        f"creates the tag v{p.next}, which runs `release.yml` and `deploy-space.yml`. The go-live gate still decides "
        "which datasets the deployed connector serves.",
        "",
        f"The {p.bump} bump comes from: "
        + "; ".join(e.subject for e in why[:5])
        + ("; ..." if len(why) > 5 else ""),
        "",
        "## Mutation (advisory, hard rule 13: blocks nothing)",
        "",
    ]
    warnings = [
        ln.removeprefix("::warning::") for ln in mutation.splitlines() if ln.startswith("::warning::")
    ]
    if warnings:
        lines += [f"> [!WARNING]\n> {w}" for w in warnings]
    else:
        lines.append(mutation.strip() or "No mutation status was read.")
    lines += ["", "## CHANGELOG", "", changelog_section(cfg, p, "on merge", "")]
    return "\n".join(lines)


def tag_needed(cfg: Config, root: Path) -> str | None:
    """HEAD's version, when HEAD changed it and no tag v<version> exists yet."""
    version = read_version(cfg, root)
    if _git(root, "tag", "--list", f"v{version}").strip():
        return None
    before = _version_at(cfg, root, "HEAD^")
    return version if before and before != [version] else None


def meta(cfg: Config, version: str) -> dict[str, str]:
    """The release branch, pull request title and commit message for `version` (an empty version: just the branch)."""
    if version:
        parse_version(version)
    return {
        "branch": cfg.branch,
        "title": cfg.title.format(version=version) if version else "",
        "message": cfg.commit_message.format(version=version) if version else "",
    }


def _output(values: dict[str, str], github_output: Path | None) -> None:
    for k, v in values.items():
        if "\n" in v or "\r" in v:
            raise ReleaseConfigError(f"{k} must be one line")
        print(f"{k}={v}")
    if github_output:
        with github_output.open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{k}={v}\n" for k, v in values.items()))


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "apply", "body", "tag-needed", "meta"):
        s = sub.add_parser(name)
        s.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        if name == "apply":
            s.add_argument("--date", default=datetime.now(UTC).strftime("%Y-%m-%d"))
        if name == "body":
            s.add_argument("--mutation", type=Path, default=None)
        if name in ("tag-needed", "meta"):
            s.add_argument("--github-output", type=Path, default=None)
        if name == "meta":
            s.add_argument("--version", required=True)
    a = ap.parse_args(argv)
    try:
        cfg = load_config(a.config)
        if a.cmd == "plan":
            p = plan(cfg, root)
            print(json.dumps(asdict(p), indent=1))
        elif a.cmd == "apply":
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", a.date):
                ap.error("--date is YYYY-MM-DD")
            p = apply(cfg, root, a.date)
            print(p.next or "")
        elif a.cmd == "body":
            mutation = a.mutation.read_text(encoding="utf-8") if a.mutation and a.mutation.is_file() else ""
            print(body(cfg, plan(cfg, root), mutation))
        elif a.cmd == "meta":
            _output(meta(cfg, a.version), a.github_output)
        else:
            _output({"version": tag_needed(cfg, root) or ""}, a.github_output)
    except (ReleaseConfigError, subprocess.CalledProcessError, OSError) as e:
        print(f"::error::The release pull request could not be prepared: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
