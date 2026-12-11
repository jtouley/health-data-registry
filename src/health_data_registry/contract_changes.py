"""Classify a contract change by contracts/_change_classes.yaml (config, not code).

The classes and the ODCS paths that belong to each are config: contracts/_change_classes.yaml (its header explains
the format). This module only applies that file, and reads no git (registry.py imports it):

    flatten      an ODCS document as {path: leaf value}; list items are named by their name, id or property
                 key, so reordering a list is not a change and a path names the same thing in both versions
    classify     the changed paths between two versions of a contract, each with the class its first matching
                 rule gives (or the config's default, the class that is never compatible)
    problems     what is wrong with one contract's change and its version bump, in plain words

contract_check.py runs it on every contract changed since the merge base (`make contract-versions`, CI's Checks
job), and `health-data-registry decide compatibility` runs it on the contract's own history.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from health_data_registry.registry import load_yaml

CONFIG = Path("contracts/_change_classes.yaml")
CONTRACTS = Path("contracts")
CONTRACT_GLOB = "*.odcs.yaml"
LEVELS = ("patch", "minor", "major")
# The version itself is the bump, never a change to classify.
IGNORED = frozenset({"version"})
_KEYS = ("name", "id", "property")
_SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


class ChangeConfigError(ValueError):
    """contracts/_change_classes.yaml is missing or malformed; nothing is classified (fail closed)."""


@dataclass(frozen=True)
class ChangeClass:
    name: str
    bumps: tuple[str, ...]
    compatible: bool
    description: str


@dataclass(frozen=True)
class Rule:
    change_class: str
    pattern: str
    regex: re.Pattern[str]


@dataclass(frozen=True)
class ChangeConfig:
    classes: tuple[ChangeClass, ...]  # least severe first
    rules: tuple[Rule, ...]
    default: str

    def get(self, name: str) -> ChangeClass:
        for c in self.classes:
            if c.name == name:
                return c
        known = ", ".join(c.name for c in self.classes)
        raise ChangeConfigError(f"unknown change class {name!r}; {CONFIG} declares {known}")

    def severity(self, name: str) -> int:
        return [c.name for c in self.classes].index(self.get(name).name)

    def classify_path(self, path: str) -> str:
        for rule in self.rules:
            if rule.regex.fullmatch(path):
                return rule.change_class
        return self.default


def pattern_regex(pattern: str) -> re.Pattern[str]:
    """`**.` matches any prefix (or none), `**` anything, `*` within one step; everything else is literal."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**.", i):
            out.append(r"(?:.*\.)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern.startswith("[*]", i):
            out.append(r"\[[^\]]*\]")
            i += 3
        elif pattern[i] == "*":
            out.append(r"[^.\[\]]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def parse_config(doc: Any) -> ChangeConfig:
    """The config, checked strictly: a malformed file refuses everything rather than classify by guesswork."""
    if not isinstance(doc, Mapping) or doc.get("version") != 1:
        raise ChangeConfigError(f"{CONFIG}: expected a mapping with version: 1")
    classes: list[ChangeClass] = []
    for c in doc.get("classes") or []:
        name, bumps = str(c.get("name") or ""), tuple(str(b) for b in c.get("bumps") or [])
        if not name or not bumps or not set(bumps) <= set(LEVELS):
            raise ChangeConfigError(
                f"{CONFIG}: class {name!r} needs a name and bumps from {', '.join(LEVELS)}"
            )
        if not isinstance(c.get("compatible"), bool) or not str(c.get("description") or "").strip():
            raise ChangeConfigError(
                f"{CONFIG}: class {name!r} needs compatible: true|false and a description"
            )
        classes.append(ChangeClass(name, bumps, bool(c["compatible"]), str(c["description"]).strip()))
    if len({c.name for c in classes}) != len(classes) or not classes:
        raise ChangeConfigError(f"{CONFIG}: classes must be listed once each")
    names = {c.name for c in classes}
    default = str(doc.get("default") or "")
    if default not in names or next(c for c in classes if c.name == default).compatible:
        raise ChangeConfigError(f"{CONFIG}: default must name a class that is not compatible (fail safe)")
    rules: list[Rule] = []
    for r in doc.get("rules") or []:
        cls = str(r.get("class") or "")
        if cls not in names:
            raise ChangeConfigError(f"{CONFIG}: a rule names unknown class {cls!r}")
        paths = r.get("paths") or []
        if not paths:
            raise ChangeConfigError(f"{CONFIG}: the {cls} rule lists no paths")
        rules.extend(Rule(cls, str(p), pattern_regex(str(p))) for p in paths)
    return ChangeConfig(tuple(classes), tuple(rules), default)


def load_config(root: Path) -> ChangeConfig:
    path = root / CONFIG
    try:
        doc = load_yaml(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as e:
        raise ChangeConfigError(f"{CONFIG} can't be read ({e}); nothing is classified") from e
    return parse_config(doc)


def flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    """{ODCS path: leaf}. Lists of mappings are keyed by name, id or property when each item has a distinct one."""
    out: dict[str, Any] = {}
    if isinstance(node, Mapping):
        for k, v in node.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(node, list) and not node:
        pass  # an empty list is the same as no list: adding its first item changes only that item's paths
    elif isinstance(node, list) and all(isinstance(i, Mapping) for i in node):
        for key in _KEYS:
            names = [i.get(key) for i in node]
            if all(isinstance(n, str) and n for n in names) and len(set(names)) == len(names):
                for item, name in zip(node, names, strict=True):
                    out.update(flatten(item, f"{prefix}[{name}]"))
                return out
        for j, item in enumerate(node):
            out.update(flatten(item, f"{prefix}[{j}]"))
    else:
        out[prefix] = node
    return out


@dataclass(frozen=True)
class Change:
    contract_id: str
    old_version: str
    new_version: str
    paths: Mapping[str, str]  # changed path -> class

    @property
    def classes(self) -> frozenset[str]:
        return frozenset(self.paths.values())


def classify(old: Mapping[str, Any], new: Mapping[str, Any], config: ChangeConfig) -> Change:
    a, b = flatten(old), flatten(new)
    changed = sorted(p for p in a.keys() | b.keys() if p not in IGNORED and a.get(p, ...) != b.get(p, ...))
    return Change(
        contract_id=str(new.get("id") or old.get("id") or ""),
        old_version=str(old.get("version") or ""),
        new_version=str(new.get("version") or ""),
        paths={p: config.classify_path(p) for p in changed},
    )


def semver(version: str) -> tuple[int, int, int]:
    m = _SEMVER.fullmatch(version)
    if not m:
        raise ValueError(f"version {version!r} is not MAJOR.MINOR.PATCH")
    return int(m[1]), int(m[2]), int(m[3])


def bump_level(old: str, new: str) -> str | None:
    """'patch', 'minor' or 'major' for a higher version; None when the version did not go up."""
    a, b = semver(old), semver(new)
    if b <= a:
        return None
    if b[0] != a[0]:
        return "major"
    return "minor" if b[1] != a[1] else "patch"


def smallest_bump(old: str, level: str) -> str:
    """The smallest version above `old` with a bump of `level` (0.1.0, minor -> 0.2.0)."""
    major, minor, patch = semver(old)
    return {
        "patch": f"{major}.{minor}.{patch + 1}",
        "minor": f"{major}.{minor + 1}.0",
        "major": f"{major + 1}.0.0",
    }[level]


def most_severe(change: Change, config: ChangeConfig) -> ChangeClass | None:
    if not change.classes:
        return None
    return config.get(max(change.classes, key=config.severity))


def problems(
    change: Change,
    config: ChangeConfig,
    *,
    decided_to_new: bool,
) -> list[str]:
    """What is wrong with one contract's change, in plain words; [] when it may merge.

    decided_to_new: whether any compatibility decision names the new version as the one that reads older ones.
    """
    worst = most_severe(change, config)
    if worst is None:
        return []
    cid, old, new = change.contract_id, change.old_version, change.new_version
    shown = ", ".join(f"{p} ({c})" for p, c in list(change.paths.items())[:8])
    more = f" and {len(change.paths) - 8} more" if len(change.paths) > 8 else ""
    try:
        level = bump_level(old, new)
    except ValueError as e:
        return [f"{cid}: {e}"]
    suggested = smallest_bump(old, worst.bumps[0])
    if level is None:
        state = f"is still {old}" if new == old else f"went down from {old} to {new}"
        return [
            f"{cid}: the contract changed ({shown}{more}) but its version {state}; bump it to {suggested} (a "
            f"{worst.name} change needs a {' or '.join(worst.bumps)} bump)"
        ]
    out: list[str] = []
    if level not in worst.bumps:
        out.append(
            f"{cid}: a {worst.name} change ({shown}{more}) needs a {' or '.join(worst.bumps)} bump, but "
            f"{old} -> {new} is a {level} bump; set version to {suggested}"
        )
    if not worst.compatible and decided_to_new:
        out.append(
            f"{cid}: a maintainer's compatibility decision lets version {new} read an earlier release, but this is "
            f"a {worst.name} change ({shown}{more}), which a release built with the old version doesn't reflect "
            "(hard rules 2, 10 and 15). It needs a rebuilt release, never a compatibility decision. The maintainer "
            f"withdraws it with: health-data-registry decide compatibility {cid} --from OLD_VERSION --to {new} "
            '--class CLASS --withdraw --by "YOUR NAME" --reason "WHY" (the decision\'s own --from and --class)'
        )
    return out


def notices(change: Change, config: ChangeConfig, *, hub_served: bool, reads_old: bool) -> list[str]:
    """What the maintainer should plan for before the next tag, though nothing is wrong (printed, never a failure).

    reads_old: a maintainer's compatibility decision in force lets this exact new contract text read releases built
    with this exact old one (decisions.DecisionLog.compatible_from). A decision lands in a pull request of its own,
    after the contract change it names is on main, so the change itself can't carry one."""
    worst = most_severe(change, config)
    if not hub_served or worst is None or reads_old:
        return []
    cid, old, new = change.contract_id, change.old_version, change.new_version
    if not worst.compatible:
        return [
            f"{cid}: this {worst.name} change can't be decided compatible, so from the tag that carries it, hosted "
            f"reads of {cid} stop until a hub release built with {new} passes the release gate. Plan the re-pull, "
            "the gate and the tag in that order."
        ]
    return [
        f"{cid}: from the tag that carries this {worst.name} change, hosted reads of {cid} stop until the "
        f"maintainer records a compatibility decision or a hub release built with {new} passes the release gate. "
        "After this pull request merges, the maintainer records the decision in a pull request of its own: "
        f"health-data-registry decide compatibility {cid} --from {old} --to {new} --class {worst.name} "
        '--by "YOUR NAME" --reason "WHY"'
    ]
